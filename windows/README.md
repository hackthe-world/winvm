# Optional Windows desktop control

The bridge launches your own copy of agent-desktop in the signed-in Windows desktop. Anyone with its token and access to the listener can operate that account. Use a dedicated, trusted host and guest. Keep the listener on loopback and never publish a VNC, RDP or bridge URL.

1. Before starting the VM or saving the first snapshot, create the file `~/.local/share/winvm/data/forward-ports` on Linux. QEMU then forwards host loopback ports 2222 and 3389 to guest SSH and RDP. RDP availability depends on the Windows edition. Enable Windows OpenSSH Server, key authentication and local forwarding. Install PowerShell 7.2+.
2. On Linux set `WINVM_USER` to your Windows login. Use `winvm-ssh` and verify the host fingerprint against the guest console. The optional `./wait-ssh.sh` helper checks readiness with key authentication after the first connection.
3. Put the two PowerShell files from this directory and a compatible Windows `agent-desktop.exe` (original setup used v1.4.1) in a private folder under the user's home. Obtain the executable independently. Generate a unique token on the host and transfer it via verified SSH. Replace the example directory with the private folder you created. Do this once per installation.

```bash
D="$HOME/.local/share/winvm/data"
(umask 077; python3 -c 'import secrets,sys; open(sys.argv[1],"x").write(secrets.token_hex(32))' "$D/bridge-token")
scp -P 2222 -o HostKeyAlias=winvm "$D/bridge-token" "$WINVM_USER@127.0.0.1:winvm/bridge-token"
```

4. In an elevated PowerShell window, reserve the loopback URL for the intended standard account. Replace the example identity.

```powershell
netsh http add urlacl url=http://127.0.0.1:18765/ user="MACHINE\User"
```

5. In the signed-in standard user's PowerShell 7 session run `./register.ps1` from the private folder. This registers a limited logon task and starts it now. Use `./winvm-bridge.ps1` directly for a foreground run instead.
6. Run `winvm-tunnel` on Linux in a separate terminal and keep it open. This forwards host loopback port 18901 to the guest listener over SSH. Confirm the tunnel started successfully before sending a command. Reconnect after a VM switch.

```bash
winvm-desktop status
winvm-desktop list-windows
winvm-desktop launch notepad.exe
winvm-desktop snapshot --app Notepad -i
winvm-desktop screenshot ./desktop.png
```

For another Linux machine, copy [winvm-desktop-remote](../winvm-desktop-remote) there and set `WINVM_HOST` to the SSH alias of the Linux hypervisor. With the tunnel up on the hypervisor, run `./winvm-desktop-remote screenshot ./desktop.png`. The image streams back over SSH. Protect screenshots as private data.

To disable, stop the tunnel, stop and unregister the **WinVM Desktop** scheduled task, remove the URL reservation with `netsh http delete urlacl url=http://127.0.0.1:18765/` and remove both copies of the token. Old snaps can contain the token. Rotate it if you restore one.
