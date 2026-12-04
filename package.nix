{
  lib,
  python3Packages,
  git,
}:
python3Packages.buildPythonApplication {
  pname = "engineer-drill";
  version = "0.1.0";
  pyproject = true;
  __darwinAllowLocalNetworking = true;
  src = lib.cleanSource ./.;

  build-system = [ python3Packages.setuptools ];
  dependencies = [ python3Packages.textual ];
  nativeCheckInputs = [ git ];
  makeWrapperArgs = [
    "--prefix"
    "PATH"
    ":"
    (lib.makeBinPath [ git ])
  ];

  doCheck = true;
  checkPhase = ''
    runHook preCheck
    export HOME="$TMPDIR/home"
    mkdir -p "$HOME"
    export PYTHONPATH="$PWD/src:$PYTHONPATH"
    ${python3Packages.python.interpreter} -m unittest discover -s tests -v
    runHook postCheck
  '';

  pythonImportsCheck = [ "engineer_drill.app" ];
  meta = {
    description = "A terminal study partner for your projects and systems engineering";
    mainProgram = "engineer-drill";
    platforms = lib.platforms.unix;
  };
}
