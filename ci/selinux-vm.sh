#!/usr/bin/env bash
# Run the application check where it matters most: a RHEL-compatible VM with
# SELinux enforcing. Boots a throwaway AlmaLinux 10 cloud image with KVM,
# copies this checkout in and runs the tests and examples/demo-app.sh as an
# ordinary user with rootless Podman.
# Needs: KVM, qemu-system-x86_64, qemu-img, cloud-localds, ssh, curl.
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
base=https://repo.almalinux.org/almalinux/10/cloud/x86_64/images
image=AlmaLinux-10-GenericCloud-latest.x86_64.qcow2
vm=$(mktemp -d)
trap 'kill "$(cat "$vm/pid" 2>/dev/null)" 2>/dev/null || true; rm -rf "$vm"' EXIT
cd "$vm"

echo "== Download and verify the image"
curl -fsSL --retry 3 -O "$base/$image"
curl -fsSL --retry 3 "$base/CHECKSUM" | grep " $image\$" | sha256sum -c -

echo "== Boot"
ssh-keygen -q -t ed25519 -N '' -f key
printf '#cloud-config\nssh_authorized_keys:\n  - %s\n' "$(cat key.pub)" > user-data
cloud-localds seed.img user-data
qemu-img create -q -f qcow2 -b "$image" -F qcow2 disk.qcow2 20G
qemu-system-x86_64 -enable-kvm -cpu host -smp 2 -m 4096 -display none -daemonize \
  -pidfile pid -serial file:console.log \
  -drive file=disk.qcow2,if=virtio -drive file=seed.img,if=virtio,format=raw \
  -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:2222-:22
guest() {
  ssh -q -i key -p 2222 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o ConnectTimeout=5 almalinux@127.0.0.1 "$@"
}
for _ in $(seq 60); do guest true && break; sleep 3; done
guest true || { tail -50 console.log; exit 1; }

echo "== Install and copy the checkout"
guest 'sudo dnf -yq install epel-release && sudo dnf -yq install podman restic python3 tar' >/dev/null
tar -C "$repo" --exclude=.git -cf - . | guest 'mkdir repo && tar -C repo -xf -'

echo "== Run"
guest bash -s <<'GUEST'
set -euo pipefail
cd repo
. /etc/os-release
echo "$PRETTY_NAME, SELinux $(getenforce), $(podman --version), $(restic version | cut -d' ' -f1-2), user $(id -un)"
[ "$(getenforce)" = Enforcing ]
PYTHONPATH=src python3 -m unittest discover -s tests -p test_app_check.py
./examples/demo-app.sh
echo "== SELinux still $(getenforce)"
[ "$(getenforce)" = Enforcing ]
GUEST
