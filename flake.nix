{
  description = "skydive-netem: real-time network impairment API for one client behind a Linux bridge";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: rec {
        skydive-netem = pkgs.python3Packages.buildPythonApplication {
          pname = "skydive-netem";
          version = "0.2.0";
          pyproject = true;
          src = ./.;
          build-system = [ pkgs.python3Packages.setuptools ];
          # tc/ip/bridge, ethtool for receive offload, iptables for --open-firewall
          makeWrapperArgs = [
            "--prefix" "PATH" ":" (pkgs.lib.makeBinPath [ pkgs.iproute2 pkgs.ethtool pkgs.iptables ])
          ];
          nativeCheckInputs = [ pkgs.python3Packages.unittestCheckHook ];
          unittestFlags = [ "-s" "tests" "-v" ];
          meta = {
            description = "Real-time netem impairment API for one client behind a Linux bridge";
            license = pkgs.lib.licenses.mit;
            platforms = pkgs.lib.platforms.linux;
            mainProgram = "skydive-netem";
          };
        };
        default = skydive-netem;
      });

      apps = forAll (pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${pkgs.stdenv.hostPlatform.system}.default}/bin/skydive-netem";
        };
      });

      nixosModules.default = import ./nix/module.nix self;

      devShells = forAll (pkgs: {
        default = pkgs.mkShell { packages = [ pkgs.python3 pkgs.iproute2 pkgs.ethtool pkgs.iptables pkgs.iputils ]; };
      });
    };
}
