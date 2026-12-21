# virtinst

Create standalone KVM guests under `/home/_kvm/images` from official cloud images (Ubuntu, Rocky Linux, Oracle Linux, openSUSE Leap, etc.) using `virt-install` and `cloud-init`. Once the VM gets a DHCP IP, its `Host <name>` entry is automatically added to (or updated in) `~/.ssh/config`.

## Setup

Copy the cloud-init template and add your SSH public key(s) under `ssh_authorized_keys` (`user-data.yaml` is gitignored):

```bash
cp user-data.yaml.example user-data.yaml
```

## Usage

List available cloud images:

```bash
./virtinst -L
```

Create an Ubuntu 24.04 VM (downloads directly to `/home/_kvm/images/ubt24.qcow2` and resizes to 128 GiB):

```bash
./virtinst -n ubt24 -i ubuntu24.04
```

Create a Rocky 9, Oracle Linux 9, or openSUSE Leap 15.6 VM:

```bash
./virtinst -n rocky9 -i rocky9 -s 64 -r 8192 -c 4
./virtinst -n ol9 -i ol9
./virtinst -n leap156 -i leap15.6
```

Create from an arbitrary URL:

```bash
./virtinst -n ubt24 -i https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img -o ubuntu24.04
```

## Temporary `virtiofs` Share

VMs created by `virtinst` enable shared `memfd` backing so a host directory can be attached for a single run without modifying the VM's persistent config.

Create a device snippet (e.g. `fs-srcs.xml`):

```xml
<filesystem type='mount' accessmode='passthrough'>
  <driver type='virtiofs'/>
  <source dir='/home/jxiong/srcs'/>
  <target dir='srcs'/>
</filesystem>
```

Start a shut-off VM with the share attached at boot (disappears automatically on next shutdown):

```bash
virsh start <vm> --paused
virsh attach-device <vm> fs-srcs.xml --live
virsh resume <vm>
```

Or hot-attach/detach on an already-running VM:

```bash
virsh attach-device <vm> fs-srcs.xml --live
ssh <vm> 'sudo mount -t virtiofs srcs /mnt'

# When done:
ssh <vm> 'sudo umount /mnt'
virsh detach-device <vm> fs-srcs.xml --live
```

If you want it to auto-mount on boot only when attached, add a `nofail` entry in the guest's `/etc/fstab`:

```fstab
srcs  /home/jxiong/srcs  virtiofs  defaults,nofail  0  0
```

## Legacy ISO Installation

If you need an interactive serial-console install from a DVD ISO under `/home/_kvm/iso/` instead of a cloud image (adjust `--name`, `--osinfo`, and `--location` as needed, e.g. `rocky8` / `rocky9`):

```bash
virt-install --connect qemu:///system \
  --name rocky9 \
  --osinfo rocky9 \
  --memory 16384 \
  --memorybacking source.type=memfd,access.mode=shared \
  --vcpus 8 \
  --disk pool=default,size=128,bus=virtio,format=qcow2 \
  --arch x86_64 \
  --virt-type kvm \
  --watchdog default \
  --graphics none \
  --location /home/_kvm/iso/Rocky-9.2-x86_64-dvd.iso \
  --extra-args 'console=ttyS0'
```

## Delete a VM Entirely

Check attached disks first (especially if an ISO or shared data disk is attached):

```bash
virsh domblklist <vm>
```

Stop the VM (skip if already shut off), then undefine it along with its disk(s), NVRAM, snapshots, and saved state:

```bash
virsh destroy <vm>
virsh undefine <vm> --remove-all-storage --nvram --managed-save --snapshots-metadata
```

If the VM has an attached ISO or extra disk you want to keep, replace `--remove-all-storage` with `--storage vda` (naming only the target(s) to delete).

Optional SSH cleanup: remove the `Host <vm>` block from `~/.ssh/config` and clear the old host key with `ssh-keygen -R <ip>`.

