{
  description = "Bottles Native+ - Run Windows Software on Linux natively, without Flatpak";

  inputs = {
    nixpkgs.url = "https://channels.nixos.org/nixpkgs-unstable/nixexprs.tar.zst";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
      ...
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs {
          inherit system;
          config.allowUnfree = true; # required for lsfg-vk (cc-by-nc-nd-4.0)
        };
        version = nixpkgs.lib.removeSuffix "\n" (builtins.readFile ./VERSION);

        bottles-native-plus-unwrapped = pkgs.callPackage ./nix/package.nix {
          inherit version;
          src = self;
          inherit (pkgs) file kmod;
          obs-vkcapture = pkgs.obs-studio-plugins.obs-vkcapture;
        };
      in
      {
        packages = {
          bottles-native-plus-unwrapped = bottles-native-plus-unwrapped;
          bottles-native-plus = pkgs.callPackage ./nix/fhsenv.nix {
            inherit bottles-native-plus-unwrapped;
            inherit (pkgs) vkbasalt umu-launcher;
            obs-vkcapture = pkgs.obs-studio-plugins.obs-vkcapture;
          };
          default = self.packages.${system}.bottles-native-plus;
        };

        checks = {
          bottles-native-plus = self.packages.${system}.bottles-native-plus;
          bottles-native-plus-unwrapped =
            self.packages.${system}.bottles-native-plus-unwrapped;
        };

        devShells.default = pkgs.mkShell {
          name = "bottles-native-plus-dev";
          nativeBuildInputs = with pkgs; [
            pkgs.cachix
            meson
            ninja
            blueprint-compiler
            pkg-config
            python3
            wrapGAppsHook4
            gtk4
            libadwaita
            appstream-glib
            desktop-file-utils
            dbus
            xvfb
            xvfb-run
          ];
          buildInputs =
            bottles-native-plus-unwrapped.buildInputs ++ bottles-native-plus-unwrapped.propagatedBuildInputs;
        };
      }
    );
}
