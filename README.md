# virtinst

Create standalone KVM guests in the active `default` directory pool on `qemu:///system` from official cloud images (Ubuntu, Rocky Linux, Oracle Linux, openSUSE Leap, etc.) using `virt-install` and `cloud-init`.

## Setup

Use Python 3.9 or later with PyYAML, `virsh`, `virt-install`, `qemu-img`, `ssh-keygen`, `curl` and an ISO builder such as `xorriso`. You need write access to the pool directory. Check its path with `virsh -c qemu:///system pool-dumpxml default`.

Copy the template once and edit the usernames and `ssh_authorized_keys` in `user-data.yaml`. Git ignores your local copy.

```bash
cp -n user-data.yaml.example user-data.yaml
```

## SSH aliases

Once the VM gets an IPv4 address, `virtinst` writes `~/.ssh/kvm.d/<name>.conf` for the user who ran it. It creates the directory and adds `Include ~/.ssh/kvm.d/*.conf` at the top of `~/.ssh/config` if needed. You can then run `ssh <name>`.

Keep custom options such as `User` in the main config. Generated aliases use `StrictHostKeyChecking accept-new`. SSH saves the first key without prompting and refuses changed keys. Recreating a VM replaces its file without removing saved host keys.

## Usage

`-m` / `--memory` takes whole GiB (default: 16). For example, use `-m 8` for 8 GiB. Use `--mac` to specify a MAC address.

By default, `virtinst` enables multiqueue `vhost-net` matching `--cpus` (`rx_queue_size=1024`; override with `--queues N`) and on multi-NUMA hosts pins vCPUs, emulator/`vhost`/disk `iothread` threads, and memory to a single host NUMA node (`--numa auto` by default; pass `--numa 0` to co-locate communicating VMs on one node, or `--numa none` to disable). Extra `--disk` raw targets use `cache=none`, `io=native`, and one dedicated QEMU `iothread` per disk.

```bash
./virtinst -L                    # Show current releases
./virtinst -L -v                 # Include download URLs (-Lv also works)
./virtinst -L rocky -v           # Show only Rocky images and URLs
./virtinst -L rocky9             # Include archived point releases
./virtinst -n ubt24 -i ubuntu24.04
./virtinst -n rocky10 -i rocky10 -s 64 -m 8 -c 4
./virtinst -n ol9 -i ol9
./virtinst -n leap156 -i leap15.6
```

`rocky10` follows the latest Rocky 10 release. `rocky9.4` selects a point release. Rocky 10 presets use UEFI without Secure Boot. Use `-U` to request this for other images.

Preview a VM with two sparse raw disks (one in a non-default `lustre` directory pool) and a persistent virtiofs share:

```bash
./virtinst --name lab --image rocky9.4 --size 64 --memory 8 --cpus 4 \
    --disk mdt,8 --disk ost1,32,lustre --share "$HOME/srcs:srcs" --dry-run
```

The preview checks the host and queries image metadata. It does not download the disk, create a VM or change SSH settings. Remove `--dry-run` to provision the guest.

The root disk is `lab.qcow2` in the `default` pool. Extra `--disk LABEL,GiB[,POOL]` targets are `<name>-<label>.raw` (for example `lab-mdt.raw` in `default` and `lab-ost1.raw` in `lustre`). Each label becomes the disk serial, sizes are in GiB, and omitting `POOL` uses `default`. Non-default pools must be active `dir` storage pools on `qemu:///system` that you can write to. If any target already exists, the command stops. Inspect and handle existing files manually.

`--share DIR:TAG` exposes the host directory to the guest on every boot. Only share directories you trust the guest to modify. Mount the example inside the guest with `sudo mount -t virtiofs srcs /mnt`.

### Wait for first boot

By default, `virtinst` returns after it finds an IPv4 address and sets up the SSH alias. To wait for provisioning, run:

```bash
./virtinst -n ubt24 -i ubuntu24.04 -w
```

`-w` (`--wait`) allows up to 2 minutes for noninteractive SSH login and then 15 minutes for `sudo -n cloud-init status --wait --long`. The guest must accept your key for the username used by `ssh <name>`. Set `User` in your SSH config if your guest login differs from your local username. If passwordless sudo is unavailable, `virtinst` prints a warning and exits `0` once SSH is ready.

Cloud-init runs inside the guest. On first boot it reads the hostname and your cloud configuration, creates users, installs packages and runs `runcmd`. The wait returns an error if SSH fails or cloud-init does not report a clean finish. The VM and disks remain intact. Check `ssh <name> sudo -n cloud-init status --long` or `virsh console <name>`. The guest agent status is informational.

### Image verification and recovery

Presets verify SHA-256 against the upstream catalog before resizing. For a custom URL, supply a trusted digest. For a local file, the digest is optional. Local overlays are flattened and downloaded images must be standalone.

```bash
./virtinst -n custom -i "$IMAGE_URL" --sha256 "$SHA256" -o ubuntu24.04
```

If installation fails after disk creation, check `virsh -c qemu:///system dominfo lab` before handling the retained files. An IPv4 timeout returns a nonzero status and leaves the VM intact. An IP address does not mean cloud-init has finished.

Run the offline tests with `python3 -B -m unittest -v`. They use temporary disks and do not create guests.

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

For an interactive installation from a DVD ISO, adjust `--name`, `--osinfo`, and `--location` below.

This example calls `virt-install` directly. It takes memory in **MiB**, so `--memory 16384` is equivalent to `./virtinst -m 16` (16 GiB).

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

Optional SSH cleanup: remove `~/.ssh/kvm.d/<vm>.conf`. Keep the shared `Include` directive.

