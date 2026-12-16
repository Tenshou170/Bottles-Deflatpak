{
  pkgs ? import <nixpkgs> {
    # lsfg-vk is unfree (cc-by-nc-nd-4.0); the flake sets this too.
    config.allowUnfree = true;
  },
}:

let
  version = pkgs.lib.removeSuffix "\n" (builtins.readFile ./VERSION);
  src = pkgs.lib.cleanSourceWith {
    src = ./.;
    filter =
      path: type:
      let
        base = baseNameOf path;
      in
      !(builtins.elem base [
        "build"
        "builddir"
        "build-dir"
        "venv"
        ".venv"
        "result"
        "repo"
        "mesonbuild"
        ".mypy_cache"
        ".pytest_cache"
        ".pre-commit-cache"
      ]);
  };

  bottles-native-plus-unwrapped = pkgs.callPackage ./nix/package.nix {
    inherit version src;
    inherit (pkgs) file kmod;
    obs-vkcapture = pkgs.obs-studio-plugins.obs-vkcapture;
  };
in
let
  bottles-native-plus = pkgs.callPackage ./nix/fhsenv.nix {
    inherit bottles-native-plus-unwrapped;
    inherit (pkgs) vkbasalt umu-launcher;
    obs-vkcapture = pkgs.obs-studio-plugins.obs-vkcapture;
  };
in
bottles-native-plus
// {
  unwrapped = bottles-native-plus-unwrapped;
  # For better CLI experience with nix-build -A:
  bottles-native-plus = bottles-native-plus;
  bottles-native-plus-unwrapped = bottles-native-plus-unwrapped;
}
