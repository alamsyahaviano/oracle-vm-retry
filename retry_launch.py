"""Keep trying to create the Always Free ARM VM in Oracle Cloud until capacity frees up.

Run: ~/.oci/venv/bin/python ~/oracle-vm-retry/retry_launch.py
Uses ~/.oci/config (API key) and ~/.ssh/oracle_glitchtip.pub (SSH key).
"""
import base64
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

import oci

NAME = "glitchtip"
IMAGE_OS, IMAGE_VERSION = "Canonical Ubuntu", "24.04"
SHAPE = "VM.Standard.A1.Flex"
# Tried in order each round. All stay inside the Always Free limit (4 OCPU / 24 GB).
SIZES = [(2, 12), (1, 6)]
RETRY_SECONDS = 90
RATE_LIMIT_EXTRA_SECONDS = 60
SSH_PUB = os.path.expanduser("~/.ssh/oracle_glitchtip.pub")
# RUN_MINUTES (GitHub Actions): stop retrying after this long so the job ends before
# GitHub's 6 hour limit; the workflow then starts the next run. Unset = run forever.
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "0"))
DEADLINE = time.time() + RUN_MINUTES * 60 if RUN_MINUTES else None


def out_of_time():
    return DEADLINE is not None and time.time() > DEADLINE
# Runs once on first boot and installs GlitchTip (see cloud-init.sh).
CLOUD_INIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloud-init.sh")

config = oci.config.from_file()
tenancy = config["tenancy"]
identity = oci.identity.IdentityClient(config)
compute = oci.core.ComputeClient(config)
network = oci.core.VirtualNetworkClient(config)


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def notify(msg):
    if sys.platform == "darwin":
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "Oracle VM"'])
    else:
        # The workflow turns notify.txt into a GitHub issue, which emails the repo owner.
        with open("notify.txt", "a") as f:
            f.write(msg + "\n")


def ensure_network():
    """Create VCN, internet gateway, route and public subnet with 22/80/443 open (idempotent)."""
    vcns = [v for v in network.list_vcns(tenancy).data if v.display_name == f"{NAME}-vcn"
            and v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
    else:
        log("Creating VCN")
        vcn = network.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=tenancy, cidr_blocks=["10.0.0.0/16"],
            display_name=f"{NAME}-vcn", dns_label="glitchtip")).data
        oci.wait_until(network, network.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")

    subnets = [s for s in network.list_subnets(tenancy, vcn_id=vcn.id).data
               if s.lifecycle_state == "AVAILABLE"]
    if subnets:
        return subnets[0].id

    igws = network.list_internet_gateways(tenancy, vcn_id=vcn.id).data
    if igws:
        igw = igws[0]
    else:
        log("Creating internet gateway")
        igw = network.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=tenancy, vcn_id=vcn.id, is_enabled=True,
            display_name=f"{NAME}-igw")).data
        oci.wait_until(network, network.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE")

    network.update_route_table(vcn.default_route_table_id, oci.core.models.UpdateRouteTableDetails(
        route_rules=[oci.core.models.RouteRule(
            destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=igw.id)]))

    def tcp_in(port):
        return oci.core.models.IngressSecurityRule(
            protocol="6", source="0.0.0.0/0",
            tcp_options=oci.core.models.TcpOptions(
                destination_port_range=oci.core.models.PortRange(min=port, max=port)))

    network.update_security_list(vcn.default_security_list_id, oci.core.models.UpdateSecurityListDetails(
        ingress_security_rules=[tcp_in(22), tcp_in(80), tcp_in(443)],
        egress_security_rules=[oci.core.models.EgressSecurityRule(destination="0.0.0.0/0", protocol="all")]))

    log("Creating public subnet")
    subnet = network.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=tenancy, vcn_id=vcn.id, cidr_block="10.0.0.0/24",
        display_name=f"{NAME}-subnet", dns_label="public",
        prohibit_public_ip_on_vnic=False)).data
    oci.wait_until(network, network.get_subnet(subnet.id), "lifecycle_state", "AVAILABLE")
    return subnet.id


def existing_instance():
    for i in compute.list_instances(tenancy).data:
        if i.display_name == NAME and i.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return i
    return None


def latest_image():
    imgs = compute.list_images(tenancy, operating_system=IMAGE_OS, operating_system_version=IMAGE_VERSION,
                               shape=SHAPE, sort_by="TIMECREATED", sort_order="DESC").data
    return imgs[0].id


def public_ip(instance_id):
    for att in compute.list_vnic_attachments(tenancy, instance_id=instance_id).data:
        vnic = network.get_vnic(att.vnic_id).data
        if vnic.public_ip:
            return vnic.public_ip
    return None


def main():
    # Keep going through Wi-Fi drops, sleep/wake and Oracle hiccups. Every step is idempotent,
    # so starting over is safe (an already created VM is picked up by existing_instance()).
    while True:
        try:
            return run()
        except Exception as e:
            if out_of_time():
                log(f"Error ({type(e).__name__}): {str(e)[:120]}")
                return
            log(f"Error ({type(e).__name__}): {str(e)[:120]}. Retrying in 60s")
            time.sleep(60)


def run():
    subnet_id = ensure_network()
    ad = identity.list_availability_domains(tenancy).data[0].name
    image_id = latest_image()
    ssh_key = open(SSH_PUB).read().strip()
    user_data = base64.b64encode(open(CLOUD_INIT, "rb").read()).decode()
    log(f"Network ready. Retrying every {RETRY_SECONDS}s in {ad}")

    # Alternate sizes across Actions runs too.
    attempt = int(os.environ.get("GITHUB_RUN_NUMBER", "0"))
    while True:
        inst = existing_instance()
        if not inst:
            attempt += 1
            # One launch per round, alternating sizes: back-to-back launches get rate limited (429).
            for ocpus, mem in [SIZES[(attempt - 1) % len(SIZES)]]:
                try:
                    inst = compute.launch_instance(oci.core.models.LaunchInstanceDetails(
                        compartment_id=tenancy, availability_domain=ad, display_name=NAME, shape=SHAPE,
                        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                            ocpus=ocpus, memory_in_gbs=mem),
                        source_details=oci.core.models.InstanceSourceViaImageDetails(
                            image_id=image_id, boot_volume_size_in_gbs=50),
                        create_vnic_details=oci.core.models.CreateVnicDetails(
                            subnet_id=subnet_id, assign_public_ip=True),
                        metadata={"ssh_authorized_keys": ssh_key, "user_data": user_data})).data
                    log(f"Launched {ocpus} OCPU / {mem} GB on attempt {attempt}")
                    break
                except oci.exceptions.ServiceError as e:
                    log(f"Attempt {attempt} {ocpus}/{mem}: {e.status} {e.message[:90]}")
                    if e.status == 429:
                        time.sleep(RATE_LIMIT_EXTRA_SECONDS)
            if not inst:
                if out_of_time():
                    log("Time is up for this run; the next run takes over")
                    return
                time.sleep(RETRY_SECONDS)
                continue

        oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING",
                       max_wait_seconds=900)
        ip = public_ip(inst.id)
        log(f"VM RUNNING. Public IP: {ip}")
        log(f"SSH: ssh -i ~/.ssh/oracle_glitchtip ubuntu@{ip}")
        notify(f"VM ready: {ip}. Installing GlitchTip...")

        log("Waiting for GlitchTip to finish installing (usually 5-10 min)")
        deadline = time.time() + 30 * 60
        while time.time() < deadline:
            try:
                if urllib.request.urlopen(f"http://{ip}/", timeout=10).status == 200:
                    log(f"GLITCHTIP READY: http://{ip}  (sign up there; first account only)")
                    notify(f"GlitchTip ready: http://{ip}")
                    return
            except Exception:
                pass
            time.sleep(20)
        log(f"GlitchTip not answering after 30 min. Check: ssh -i ~/.ssh/oracle_glitchtip ubuntu@{ip} "
            "'sudo tail -50 /var/log/glitchtip-setup.log'")
        notify("VM is up but GlitchTip setup needs a look")
        return


if __name__ == "__main__":
    main()
