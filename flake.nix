{
  description = "gemini-proxy dev shell — libstdc++ (greenlet/patchright), Nix Chromium, Xvfb/xdpyinfo";

  # "flake:nixpkgs" resolves via the registry — on this machine that is the
  # system-pinned nixpkgs, elsewhere the default registry entry.
  # flake.lock pins the exact revision either way.
  inputs.nixpkgs.url = "flake:nixpkgs";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShell {
            packages = with pkgs; [
              chromium # CHROME_BIN target (no /opt/google/chrome on NixOS)
              xorg-server # provides Xvfb
              xdpyinfo # used by BrowserManager._ensure_xvfb() to probe $DISPLAY
              python3 # matches the existing .venv (3.14.x); uv can recreate it if deleted
              uv
            ];

            shellHook = ''
              # .venv's greenlet wheel needs libstdc++.so.6, which NixOS does not
              # put on the default loader path.
              export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib ]}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

              # app.config reads CHROME_BIN from the environment (overrides .env);
              # without it, Patchright looks for channel "chrome" at /opt/google/chrome/chrome.
              export CHROME_BIN="$(command -v chromium)"

              # HEADLESS=false is the default: let BrowserManager spawn its own
              # Xvfb on $XVFB_DISPLAY (:99) instead of inheriting a possibly
              # dead/stale $DISPLAY from the outer session.
              unset DISPLAY

              echo "gemini-proxy shell: CHROME_BIN=$CHROME_BIN"
              echo "  run with: ./run.sh   (profile: ./chrome_profile, sign into Google once)"
            '';
          };
        }
      );
    };
}
