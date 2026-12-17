<div align="center">
  <img src="https://raw.githubusercontent.com/bottlesdevs/Bottles/main/data/icons/hicolor/scalable/apps/com.usebottles.bottles.svg" width="64">
  <h1 align="center">Bottles Native+</h1>
  <p align="center">Run Windows Software on Linux — Natively, without Flatpak</p>
</div>

<br/>

<div align="center">
  <a href="https://github.com/Tenshou170/bottles-native-plus/blob/main/COPYING.md">
    <img src="https://img.shields.io/badge/License-GPL--3.0-blue.svg">
  </a>

  <hr />

<a href="https://docs.usebottles.com">Upstream Documentation</a> ·
<a href="#nix--nixos">Nix/NixOS Documentation</a> ·
<a href="https://github.com/Tenshou170/bottles-native-plus/issues">Issues</a>

</div>

<br/>

![Bottles Dark](docs/screenshot-dark.png#gh-dark-mode-only)![Bottles Light](docs/screenshot-light.png#gh-light-mode-only)

> [!NOTE]
> **Rebrand:** This project is now called **Bottles Native+**.
>
> The repository codename and packaging name are `bottles-native-plus`.
> The app identity stays close to upstream Bottles. The old `bottles-deflatpak` packaging name is retired in this project.

## About

**Bottles Native+** is a fork of [Bottles](https://github.com/bottlesdevs/Bottles) built around native Linux execution. It removes Flatpak-specific dependencies and sandbox assumptions so the application builds and runs with standard system packages and Meson.

This project started as a deflatpak-style native packaging effort and has grown beyond that into a broader native Bottles fork. Its current focus is on safe program launch, configurable Unix and Windows path handling, browser and login redirect handoff, and a deny-by-default `bubblewrap` sandbox.

### Key Distinctions

#### 🏗️ Architecture: True Native Execution

Unlike upstream, this fork is stripped of Flatpak assumptions. It uses your system libraries and runners directly, eliminating container overhead and `FLATPAK_ID` dependency checks.

#### 🛡️ Security: Hardened Native Sandboxing

The standard container model is replaced with a **deny-by-default** sandbox powered by `bubblewrap`. You have granular control over what resources, such as GPU, display, sound, and network, are shared with Windows applications. If a bottle's Dedicated Sandbox is enabled but `bubblewrap` is unavailable, launch fails with an explicit error instead of silently running unsandboxed.

When `xdg-dbus-proxy` is installed, sandboxed programs get a filtered session bus that only allows portal calls instead of the full user bus. If it is missing, the host bus socket is exposed and `bottles-cli info health-check` reports a suggestion to install it.

#### Sandbox permissions

| Option | What the sandbox gets | Default |
| :--- | :--- | :--- |
| Dedicated Sandbox | Enables the `bwrap` sandbox for this bottle. Without `bwrap`, launch fails. | Off |
| Share GPU | DRI devices, NVIDIA device nodes, and Vulkan/GL driver paths (read-only). | On |
| Share Display | X11/Wayland sockets and desktop environment variables. | On |
| Share Sound | PulseAudio and PipeWire sockets. | Off |
| Share Network | Network namespace and `/etc/resolv.conf`. | Off |
| Share Input Devices | `/dev/input` (controllers and global input). | Off |
| Share USB Devices | `/dev/bus/usb`. | Off |
| Share Webcam | `/dev/video0`. | Off |
| Share Home Directory | The whole home folder, read-write. This weakens the sandbox significantly. | Off |
| HIDRAW devices | Only the selected vendor/product HID devices. | Off |
| Host files | `/etc` read-only when enabled; a minimal set of `/etc` files is always shared. | Off |
| D-Bus | Filtered `xdg-dbus-proxy` bus with portal access when available; host bus socket otherwise. | On with display/sound |

Bottle snapshots are stored in `.bottles-snapshots` inside each bottle. Old `.fvs2` histories and legacy `states/states.yml` snapshots are imported into this native store, and the old data is kept untouched.

#### 🎮 Compatibility: Modernized Proton Support

Integration with `umu-launcher` and official `proton` scripts helps games run in a Steam-accurate environment with `protonfixes` support, regardless of how they were installed.

#### 📦 Distribution: Distro-Agnostic Packaging

The source builds directly with Meson/Ninja. Native packaging files are included for:

- **Fedora/RHEL** (RPM)
- **Debian/Ubuntu** (DEB)
- **Arch Linux** (PKGBUILD/ZST)
- **Nix / NixOS** (Flake & Legacy)
- **Universal** (distro-agnostic tarball)

## Installation

### From source

See [Building](#building) below.

### Distribution packages

Pre-made packaging files are included for several distributions:

| Distribution | Binary / Source | Path / Link |
| :--- | :--- | :--- |
| Universal | .tar.gz | [GitHub Releases](https://github.com/Tenshou170/bottles-native-plus/releases) |
| Arch Linux | .pkg.tar.zst | [GitHub Releases](https://github.com/Tenshou170/bottles-native-plus/releases) / [Source](packaging/aur/) |
| Debian / Ubuntu | .deb | [GitHub Releases](https://github.com/Tenshou170/bottles-native-plus/releases) / [Source](packaging/deb/) |
| Fedora / RHEL | .rpm | [GitHub Releases](https://github.com/Tenshou170/bottles-native-plus/releases) / [Spec](packaging/rpm/) |
| Nix / NixOS (Flake) | Flake | [flake.nix](flake.nix) |
| Nix / NixOS (Legacy) | Default | [default.nix](default.nix) |

You can also use `build-packages.sh` to produce an installable tarball:

```bash
./build-packages.sh
```

## Building

### Prerequisites

- `meson` and `ninja`
- `blueprint-compiler`
- GTK 4, libadwaita (≥ 1.2), and GtkSourceView 5 development packages
- Python 3 with the dependencies listed in `requirements.txt`
- `cabextract`, `7zip` (or `p7zip`), `xdpyinfo`, `ImageMagick`
- `bubblewrap` (optional; required when a bottle's Dedicated Sandbox is enabled)
- `xdg-dbus-proxy` (optional; filters session bus access inside the Dedicated Sandbox)
- `umu-launcher` (optional, for enhanced Proton support)

### Build & Install

```bash
meson setup build --prefix=/usr
meson compile -C build
sudo meson install -C build
```

### Run

```bash
bottles
```

### Diagnose host readiness

Run `bottles-cli info health-check` to inspect graphics, runtime tools, and
launch prerequisites. Use `-j` for JSON output. The readiness section probes
whether Bubblewrap can create the namespaces required by Dedicated Sandbox,
whether `xdg-dbus-proxy` is available, whether 32-bit Wine support and enough
disk space exist, and whether a usable UMU launcher is available; it reports
suggested actions but does not install or change system packages. The same
summary is available in the app menu under **System Check**.

Run `bottles-cli info sandbox-test` to run a small Bubblewrap sandbox probe.

Manage native snapshots from the CLI:

```bash
bottles-cli versioning list -b MyBottle
bottles-cli versioning create -b MyBottle -m "Before update"
bottles-cli versioning restore -b MyBottle --state <state-id>
bottles-cli versioning prune -b MyBottle --keep-last 5
```

### Uninstall

```bash
sudo ninja -C build uninstall
```

## Packaging and migration

The project package is now released as **`bottles-native-plus`**. If you used **`bottles-deflatpak`** before, switch to the new package.

- Install `bottles-native-plus` instead of the old package.
- Do not keep `bottles-deflatpak` and `bottles-native-plus` installed together.
- If your package manager blocks the install because the old package is still present, remove or replace the old package first.
- Update any local install commands, scripts, or notes that still use the old package name.

In the supported packaging formats, this project replaces `bottles-deflatpak` with `bottles-native-plus`. The old project package is retired here. The new package can also serve as a substitute for a `bottles` package from official repositories.

This project is not limited to patching out Flatpak detection. Some distro packages make Bottles run natively by patching out Flatpak detection. Upstream Bottles can still carry build-time constraints when it is compiled outside its Flatpak build path. With a minimal patch, native compilation can fail or segfault if those paths are not handled. This project takes the native packaging path further than removing one detection check.

## Nix / NixOS

If you use Nix or NixOS, this repository includes a Flake for easy installation and development.

> [!TIP]
> **NixOS Users:** Using the Nix Flake is the recommended way to install this fork of Bottles. It provides a reproducible environment with all dependencies automatically managed.

### Run directly

```bash
nix run github:Tenshou170/bottles-native-plus
```

### Install using Flakes

Add this repository to your flake inputs:

```nix
{
  inputs.bottles-native-plus.url = "github:Tenshou170/bottles-native-plus";
  # ...
  outputs = { self, nixpkgs, bottles-native-plus, ... }: {
    # ...
    environment.systemPackages = [
      # Recommended: FHS wrapped version for better Wine compatibility
      bottles-native-plus.packages.${pkgs.system}.bottles-native-plus

      # Alternatively: Unwrapped version (standard package)
      # bottles-native-plus.packages.${pkgs.system}.bottles-native-plus-unwrapped
    ];
  };
}
```

The `bottles-native-plus` package (also available as `default`) is wrapped in an **FHS (Filesystem Hierarchy Standard) environment**. This is highly recommended because it provides the necessary 32-bit and 64-bit libraries that Wine and Proton runners expect.

### Development Shell

```bash
nix develop
```

### Legacy / Non-Flakes

If you do not use Flakes, you can still build and run this fork using the provided `default.nix` and `shell.nix`.

#### Build

```bash
# Build the recommended (wrapped) version
nix-build

# Build the unwrapped version explicitly
nix-build -A bottles-native-plus-unwrapped
```

#### Nix-shell

```bash
nix-shell
```

### Cachix Binary Cache

You can speed up Nix builds and reduce compilation time, especially for dependencies and the FHS environment, by using a Cachix binary cache. This project uses a dedicated cache for Bottles Native+.

#### Consuming the cache

If you are using NixOS, add the following to your configuration:

```nix
{
  nix.settings = {
    substituters = [ "https://bottles-native-plus.cachix.org" ];
    trusted-public-keys = [ "bottles-native-plus.cachix.org-1:3Nz4ipuB/25WCWgw5U/0My7jiMygSFubjpLC85Mmcf8=" ];
  };
}
```

Or use the Cachix CLI:

```bash
cachix use bottles-native-plus
```

## Contributing

Refer to the [Contributing Guide](CONTRIBUTING.md) and [Coding Guide](CODING_GUIDE.md).

The GitHub Actions test workflow runs pre-commit checks and unit tests on pull requests and main-branch pushes. A separate release workflow validates package versions and builds packages for pull requests; manually dispatch it on `main` to publish release artifacts. For Cachix setup instructions for Nix/NixOS, see the [GitHub Actions & Nix (Cachix)](CONTRIBUTING.md#github-actions--nix-cachix) section in the contributing guide.

## Upstream

This fork tracks [bottlesdevs/Bottles](https://github.com/bottlesdevs/Bottles). A weekly and manually triggerable GitHub Actions workflow reports upstream drift, separates known intentional differences, and runs focused regression tests for overlapping code paths when available. It does not merge or rebase upstream code automatically. Upstream documentation is available at [docs.usebottles.com](https://docs.usebottles.com).

## License

Bottles Native+ is licensed under the [GPL-3.0](COPYING.md). Some vendored utilities are licensed under MIT — see file headers for details.
