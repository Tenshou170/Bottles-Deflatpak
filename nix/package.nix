{
  lib,
  python3Packages,
  blueprint-compiler,
  meson,
  ninja,
  pkg-config,
  wrapGAppsHook4,
  appstream-glib,
  desktop-file-utils,
  librsvg,
  gtk4,
  gtksourceview5,
  libadwaita,
  cabextract,
  _7zz,
  libsecret,
  libportal-gtk4,
  zstd,
  vulkan-tools,
  lsfg-vk,
  xdpyinfo,
  imagemagick,
  lsb-release,
  pciutils,
  procps,
  gamemode,
  gamescope,
  mangohud,
  vkbasalt-cli,
  vmtouch,
  libportal,
  bubblewrap,
  xdg-dbus-proxy,
  umu-launcher,
  file,
  kmod,
  obs-vkcapture,
  src,
  version,
}:

let
  patool = python3Packages.patool.overridePythonAttrs (oldAttrs: {
    doCheck = false;
  });
in
python3Packages.buildPythonApplication {
  pname = "bottles-native-plus-unwrapped";
  inherit version src;

  # Note: sandbox-specific patches from upstream nixpkgs are skipped because
  # this fork (Bottles Native+) already runs natively on the host.

  nativeBuildInputs = [
    blueprint-compiler
    meson
    ninja
    pkg-config
    wrapGAppsHook4
    gtk4 # gtk4-update-icon-cache
    appstream-glib
    desktop-file-utils
  ];

  buildInputs = [
    librsvg
    gtk4
    gtksourceview5
    libadwaita
    libportal
    libportal-gtk4
    libsecret
  ];

  propagatedBuildInputs =
    with python3Packages;
    [
      pyyaml
      pycurl
      chardet
      requests
      markdown
      icoextract
      patool
      pathvalidate
      pycairo
      pygobject3
      charset-normalizer
      idna
      urllib3
      certifi
      pefile
      yara-python
    ]
    ++ [
      cabextract
      _7zz
      xdpyinfo
      imagemagick
      vkbasalt-cli
      bubblewrap
      xdg-dbus-proxy
      zstd
      vulkan-tools
      umu-launcher
      file
      kmod
      obs-vkcapture
      lsfg-vk
      gamemode
      gamescope
      mangohud
      vmtouch

      # subprocess.Popen() dependencies
      lsb-release
      pciutils
      procps
    ];

  pyproject = false;
  # Unit tests run in the dedicated GitHub Actions test workflow.
  doCheck = false;
  dontWrapGApps = true; # prevent double wrapping

  preFixup = ''
    makeWrapperArgs+=("''${gappsWrapperArgs[@]}")
  '';

  meta = {
    description = "Easy-to-use wineprefix manager (native fork)";
    homepage = "https://github.com/Tenshou170/bottles-native-plus";
    license = lib.licenses.gpl3Only;
    platforms = lib.platforms.linux;
    mainProgram = "bottles";
  };
}
