# Import into configuration.nix and set winvm.user to your local username.
{ pkgs, lib, config, ... }:
{
  options.winvm.user = lib.mkOption {
    type = lib.types.nullOr lib.types.str;
    default = null;
    description = "Local account that manages the Windows guest";
  };
  config = lib.mkIf (config.winvm.user != null) {
    environment.systemPackages = with pkgs; [
      qemu_kvm btrfs-progs iproute2 python3 openssh bash coreutils socat
    ];
    users.users.${config.winvm.user}.extraGroups = [ "kvm" ];
  };
}
