#!/usr/bin/env python3
"""Build the Windows ipatool preview with an interactive App Store terms gate."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


MODULE = "github.com/majd/ipatool/v2"
REVISION = "d69faf83c8cd35de4826f70c33342f49b2373ad0"
MODULE_SUM = "h1:m2k1XEzI5eXPI+/d6uVEns9gqqqMIASWabRSsq6/Kxw="
MOD_SUM = "h1:zQB2BDMS2MAvWitCxIMS29mO5iPliD4DLMn5VwxeRJI="
GO = "go1.26.5"
OUT = Path(__file__).resolve().parents[2] / "build/ipatool-terms"
TERMS_GATE = '''\tif !term.IsTerminal(int(os.Stdin.Fd())) {
		return errors.New("App Store terms require interactive consent")
	}
	fmt.Fprintln(os.Stderr, "Review Apple's Media Services Terms and Conditions for the account's country:")
	fmt.Fprintln(os.Stderr, "https://www.apple.com/legal/internet-services/itunes/ww/")
	fmt.Fprintf(os.Stderr, "App Store terms [%s/%s]. Type ACCEPT to submit, or Enter to cancel: ", strings.ToUpper(country), strings.Trim(string(version), `"`))
	answer, err := bufio.NewReader(os.Stdin).ReadString('\\n')
	if err != nil || strings.TrimSpace(answer) != "ACCEPT" {
		return errors.New("App Store terms were not accepted")
	}

'''
ANCHOR = "\t// Apple's Commerce UI posts the account DSID and the current version returned\n"


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise RuntimeError("Unexpected pinned ipatool source layout")
    return source.replace(old, new, 1)


def stage_source(upstream, repo):
    shutil.copytree(upstream, repo, copy_function=shutil.copyfile)
    terms = repo / "pkg/appstore/appstore_terms.go"
    source = terms.read_text(encoding="utf-8")
    source = replace_once(source, 'import (\n', 'import (\n\t"bufio"\n')
    source = replace_once(source, '\t"net/url"\n', '\t"net/url"\n\t"os"\n')
    source = replace_once(source, '\t"github.com/majd/ipatool/v2/pkg/http"\n',
                          '\t"github.com/majd/ipatool/v2/pkg/http"\n\t"golang.org/x/term"\n')
    terms.write_text(replace_once(source, ANCHOR, TERMS_GATE + ANCHOR), encoding="utf-8", newline="\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--go", default="go", help="Go executable; the build uses Go 1.26.5")
    args = parser.parse_args()
    env = dict(os.environ, GOOS="windows", GOARCH="amd64", GOAMD64="v1", CGO_ENABLED="0",
               GOTOOLCHAIN=GO, GOWORK="off", GOFLAGS="", GOENV="off", GOPRIVATE="", GONOSUMDB="",
               GONOPROXY="", GOPROXY="https://proxy.golang.org", GOSUMDB="sum.golang.org")
    OUT.mkdir(parents=True, exist_ok=True)
    module = json.loads(subprocess.check_output([args.go, "mod", "download", "-json", f"{MODULE}@{REVISION}"],
                                                env=env, cwd=OUT))
    if (module["Origin"]["Hash"], module["Sum"], module["GoModSum"]) != (REVISION, MODULE_SUM, MOD_SUM):
        raise RuntimeError("Pinned ipatool source identity did not match")
    upstream = Path(module["Dir"])
    with TemporaryDirectory(dir=OUT, prefix="source-") as folder:
        temporary = Path(folder)
        repo = temporary / "ipatool"
        stage_source(upstream, repo)
        staged = temporary / "ipatool-terms.exe"
        subprocess.run([args.go, "build", "-mod=readonly", "-trimpath", "-buildvcs=false",
                        "-ldflags", f"-X {MODULE}/cmd.version=2.8.1-terms-{REVISION[:7]}", "-o", str(staged), "."],
                       env=env, cwd=repo, check=True)
        destination = OUT / staged.name
        staged.replace(destination)
    (OUT / "LICENSE.ipatool.txt").write_bytes((upstream / "LICENSE").read_bytes())
    with destination.open("rb") as binary:
        print(f"{hashlib.file_digest(binary, 'sha256').hexdigest()}  {destination}")


if __name__ == "__main__":
    main()
