{
  buildNpmPackage,
  fetchFromGitHub,
  lib,
  nodejs_24,
}:
buildNpmPackage {
  pname = "mish-event-web";
  version = "1.0.0-unstable";

  src = fetchFromGitHub {
    owner = "stevemoraco";
    repo = "bitchat-in-browser";
    rev = "b612d4a513ab9a585aa51a39a01076b06d2338c1";
    hash = "sha256-SriWbu0+4I/JK338Fu/ayHZdaxZPsY/D4IN/7tX0Qoc=";
  };
  npmDepsHash = "sha256-/zt0Mxw9vCzfemBjMLkuNiuxe01tvrSFB0ON10x1/WE=";
  npmFlags = [ "--legacy-peer-deps" ];
  nodejs = nodejs_24;
  env.PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD = "1";
  dontNpmBuild = true;

  postPatch = ''
    cp ${../../clients/web/index.html} index.html
    cp ${../../clients/web/vite.event.config.ts} vite.event.config.ts
    cp ${../../clients/web/mish-event.tsx} src/mish-event.tsx
    cp ${../../clients/web/mish-event.css} src/mish-event.css
  '';
  buildPhase = ''
    runHook preBuild
    npm exec --offline -- vite build --config vite.event.config.ts
    runHook postBuild
  '';
  installPhase = ''
    runHook preInstall
    mkdir -p "$out"
    cp -r dist/. "$out/"
    install -m 0644 LICENSE "$out/LICENSE"
    runHook postInstall
  '';

  meta = {
    description = "BitChat In Browser with a Local Event entry point";
    license = lib.licenses.mit;
  };
}
