#!/usr/bin/env python3
"""Local MARGIN Safari updater triggered by Safari visits."""

import argparse
import ctypes
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import socket
import shutil
import subprocess
import tempfile
from time import sleep, time
from threading import Thread
from urllib.request import Request, urlopen

LABEL = "local.margin.safari.update"
LSREGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
SOURCE = "https://github.com/jiuyang5354/bilibili-margin.git"
RELEASE = "https://api.github.com/repos/jiuyang5354/bilibili-margin/releases/latest"
EXTENSION_ID = "local.margin.safari.Extension"
ADDON = Path("Contents/PlugIns/MARGIN Extension.appex")
HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("MARGIN_UPDATER_ROOT", str(HERE.parent.parent))).resolve()
DELIVERY = ROOT / "delivery/safari"
APP = DELIVERY / "MARGIN.app"
TEMPLATE = DELIVERY / "MARGIN"
STATE = DELIVERY / "updater-state"
PENDING = STATE / "pending"
PENDING_APP = PENDING / "MARGIN.app"
PROJECT = Path("MARGIN.xcodeproj/project.xcproj")
SOCKET_NAME = "Visits"
WEATHER_FIX = "458475ade1158e7652d0ef8d7837ea4800c9d58d"
WEATHER_FILES = (
    "src/background/sw.ts", "src/background/weather-location.ts",
    "src/shared/weather-location.ts", "src/content/api/weather.ts", "tests/unit/weather.test.ts",
)


def run(*args, cwd=None):
    subprocess.run(args, check=True, cwd=cwd, timeout=900)


def output(*args, cwd=None):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, cwd=cwd, timeout=30).strip()


def read_json(path):
    return json.loads(path.read_text())


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value) + "\n")
    temp.replace(path)


def bundle_info(app):
    return plistlib.loads((app / "Contents/Info.plist").read_bytes())


def identity(app):
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app))
    details = output("/usr/bin/codesign", "-dv", "--verbose=4", str(app))
    return tuple(re.search(r"^" + key + r"=(\S+)$", details, re.M)[1] for key in ("Identifier", "TeamIdentifier"))


def registered():
    return [path for _, path in registered_versions()]


def registered_versions():
    result = output("/usr/bin/pluginkit", "-m", "-A", "-D", "-v", "-i", EXTENSION_ID)
    records = []
    for line in result.splitlines():
        fields = line.split("\t")
        match = re.search(re.escape(EXTENSION_ID) + r"\(([^)]+)\)", fields[0])
        if match and len(fields) > 1:
            records.append((match[1], fields[-1]))
    return records


def unregister(app):
    addon = str(app / ADDON)
    if addon in registered():
        run("/usr/bin/pluginkit", "-r", addon)


def version(value):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Expected a three-part version")
    return tuple(map(int, value.split(".")))


def latest_release():
    request = Request(RELEASE, headers={"Accept": "application/vnd.github+json", "User-Agent": "MARGIN-Safari-Updater"})
    with urlopen(request, timeout=20) as response:
        if response.geturl() != RELEASE:
            raise ValueError("Unexpected release API URL")
        release = json.load(response)
    tag = release["tag_name"]
    if release["draft"] or release["prerelease"] or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Expected a stable MARGIN release")
    if release["html_url"] != SOURCE.removesuffix(".git") + "/releases/tag/" + tag:
        raise ValueError("Unexpected release page")
    return tag


def prepare_project(project, dist, config):
    extension = project / "MARGIN Extension"
    resources = extension / "Resources"
    shutil.copytree(dist, resources, dirs_exist_ok=True)
    manifest_path = resources / "manifest.json"
    manifest = read_json(manifest_path)
    manifest["permissions"] = list(dict.fromkeys([*manifest["permissions"], "nativeMessaging"]))
    content_script = next(s for s in manifest["content_scripts"] if "content.js" in s.get("js", []))
    content_script["js"].append("safari-update-visit.js")
    write_json(manifest_path, manifest)
    shutil.copyfile(HERE / "page.js", resources / "safari-update-visit.js")
    shutil.copyfile(HERE / "popup.js", resources / "safari-update-popup.js")
    popup = resources / "popup.html"
    html = popup.read_text()
    marker = '<script src="popup.js"></script>'
    if html.count(marker) != 1:
        raise ValueError("Could not locate Safari popup entry point")
    popup.write_text(html.replace(marker, marker + '\n  <script src="safari-update-popup.js"></script>'))
    with (resources / "background.js").open("ab") as background:
        background.write(b"\n")
        background.write((HERE / "background.js").read_bytes())
    shutil.copyfile(HERE / "SafariWebExtensionHandler.swift", extension / "SafariWebExtensionHandler.swift")

    info_path = extension / "Info.plist"
    info = plistlib.loads(info_path.read_bytes())
    info.update(MarginUpdatePort=config["port"], MarginUpdateToken=config["token"])
    info.setdefault("NSAppTransportSecurity", {})["NSAllowsLocalNetworking"] = True
    info_path.write_bytes(plistlib.dumps(info))

    project_file = project / PROJECT
    text = project_file.read_text()
    group = re.compile(r'("path": "<PROJECT>/MARGIN Extension",\s+"name": "Resources",\s+"children": \[)(.*?)(\n          \],)', re.S)
    entries = "".join(
        '\n            { "path": ' + json.dumps("Resources/" + path.name)
        + ', "target-membership": [ "MARGIN Extension/resources" ] },'
        for path in sorted(resources.iterdir()) if not path.name.startswith(".")
    )
    text, count = group.subn(lambda m: m[1] + entries + m[3], text)
    if count != 1:
        raise ValueError("Could not locate Safari extension resources in Xcode project")
    setting = '        "INFOPLIST_FILE": "MARGIN Extension/Info.plist",'
    if setting not in text:
        raise ValueError("Could not locate Safari native signing settings")
    text = text.replace(setting, '        "ENABLE_OUTGOING_NETWORK_CONNECTIONS": "YES",\n' + setting)
    project_file.write_text(text)
    return resources


def build_app(dist, target, config, destination=PENDING_APP):
    old_id = identity(APP)
    old_addon_id = identity(APP / ADDON)
    with tempfile.TemporaryDirectory(prefix="build-", dir=STATE) as temp:
        root = Path(temp)
        project = root / "MARGIN"
        shutil.copytree(TEMPLATE, project, ignore=shutil.ignore_patterns("Resources", "xcuserdata"))
        # Preserve the host app's template resources as well as the extension payload.
        shutil.copytree(TEMPLATE / "MARGIN/Resources", project / "MARGIN/Resources")
        resources = prepare_project(project, dist, config)
        build_number = int(bundle_info(APP)["CFBundleVersion"]) + 1
        run("/usr/bin/codesign", "-d", "--extract-certificates=" + str(root / "cert-"), str(APP))
        certificate = output("/usr/bin/shasum", "-a", "1", str(root / "cert-0")).split()[0].upper()
        run("/usr/bin/xcodebuild", "-quiet", "-project", str(project / "MARGIN.xcodeproj"), "-scheme", "MARGIN",
            "-configuration", "Release", "-destination", "platform=macOS", "-derivedDataPath", str(root / "DerivedData"),
            "CODE_SIGN_STYLE=Manual", "CODE_SIGN_IDENTITY=" + certificate, "DEVELOPMENT_TEAM=" + old_id[1],
            "MARKETING_VERSION=" + target, "CURRENT_PROJECT_VERSION=" + str(build_number), "build")
        app = root / "DerivedData/Build/Products/Release/MARGIN.app"
        try:
            # Launch Services must be able to inspect the installed bundle. Keep the
            # updater's working directories private, with standard app permissions.
            run("/bin/chmod", "-R", "a+rX", str(app))
            if identity(app) != old_id or identity(app / ADDON) != old_addon_id:
                raise ValueError("Signed app identity changed")
            built = app / ADDON / "Contents/Resources"
            for item in resources.rglob("*"):
                if item.is_file() and (built / item.relative_to(resources)).read_bytes() != item.read_bytes():
                    raise ValueError("Packaged resource mismatch: " + item.name)
            if bundle_info(app)["CFBundleShortVersionString"] != target:
                raise ValueError("Host version does not match requested version")
        finally:
            unregister(app)
        destination.parent.mkdir(exist_ok=True)
        if destination.exists():
            swap_apps(app, destination)
        else:
            app.rename(destination)


def ensure_ime_guards(checkout):
    """Patch only the search handlers. Safari can end composition before Enter."""
    handlers = {
        "command-palette.ts": "const handleInputKey = (e: KeyboardEvent) => {",
        "hero-search.ts": "input.addEventListener('keydown', (e) => {",
    }
    original = "if (e.isComposing) return;"
    fixed = "if (e.isComposing || e.keyCode === 229) return;"
    for name, handler in handlers.items():
        path = checkout / "src/content/ui" / name
        source = path.read_text()
        # Only accept the first guard inside the expected handler, never a global shortcut.
        pattern = re.escape(handler) + r"\s*(?:e\.stopPropagation\(\);\s*)?(?://[^\n]*\n\s*)*"
        matches = list(re.finditer(pattern, source))
        if len(matches) != 1:
            raise ValueError(f"Cannot uniquely identify Safari search handler in {name}")
        start = matches[0].end()
        if source.startswith(fixed, start):
            continue
        if not source.startswith(original, start):
            raise ValueError(f"Unexpected Safari IME guard in {name}")
        path.write_text(source[:start] + fixed + source[start + len(original):])


def weather_patch():
    """Freeze only the reviewed weather delta, independent of the current branch."""
    def diff(context, paths):
        return subprocess.check_output([
            "/usr/bin/git", "diff", "--no-ext-diff", "--no-color", f"-U{context}",
            WEATHER_FIX + "^", WEATHER_FIX, "--", *paths,
        ], cwd=ROOT, timeout=30)

    # The worker edits replace entire unique lines. Adjacent imports and the
    # leading file comment changed upstream. Keep context for insertion hunks.
    return diff(0, WEATHER_FILES[:2]) + diff(1, WEATHER_FILES[2:])


def ensure_weather_fix(checkout, patch):
    # Check each file separately so an upstreamed file is not patched twice.
    for name in WEATHER_FILES:
        if f"diff --git a/{name} b/{name}\n".encode() not in patch:
            raise ValueError(f"Missing Safari weather patch for {name}")
        # Allow the first hunk to shift past a newly added file header.
        cmd = ["/usr/bin/git", "apply", "--unidiff-zero", "--include=" + name]
        if subprocess.run([*cmd, "--reverse", "--check"], input=patch, cwd=checkout,
                          capture_output=True).returncode == 0:
            continue
        subprocess.run(cmd, input=patch, cwd=checkout, check=True)


def prepare_release(tag, config):
    with tempfile.TemporaryDirectory(prefix="release-", dir=STATE) as temp:
        checkout = Path(temp)
        run("/usr/bin/git", "init", "-q", cwd=checkout)
        run("/usr/bin/git", "fetch", "--depth=1", "--no-tags", SOURCE, "refs/tags/" + tag, cwd=checkout)
        run("/usr/bin/git", "checkout", "--detach", "FETCH_HEAD", cwd=checkout)
        if read_json(checkout / "public/manifest.json")["version"] != tag[1:]:
            raise ValueError("Release tag and manifest version disagree")
        ensure_ime_guards(checkout)
        ensure_weather_fix(checkout, (HERE / "weather.patch").read_bytes())
        run(config["npm"], "ci", "--ignore-scripts", "--no-audit", "--no-fund",
            "--registry=https://registry.npmjs.org/", "--replace-registry-host=always", cwd=checkout)
        run(config["npm"], "run", "build", cwd=checkout)
        run(config["npm"], "run", "test:unit", cwd=checkout)
        build_app(checkout / "dist", tag[1:], config)


def swap_apps(first, second):
    # macOS RENAME_SWAP keeps the installed path valid even if the process stops mid-update.
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(os.fsencode(first), os.fsencode(second), 0x00000002):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def build_version(app):
    info = bundle_info(app)
    return version(info["CFBundleShortVersionString"]), int(info["CFBundleVersion"])


def register_current(retired):
    installed_version = bundle_info(APP / ADDON)["CFBundleShortVersionString"]
    expected = [(installed_version, str(APP / ADDON))]
    run(LSREGISTER, "-f", str(APP))
    # PlugInKit can briefly report the moved bundle or return its previous scan.
    for _ in range(20):
        for path in retired:
            unregister(path)
        run("/usr/bin/pluginkit", "-a", str(APP / ADDON))
        if registered_versions() == expected:
            return
        sleep(0.25)
    raise ValueError(f"Expected {expected!r}; PlugInKit returned {registered_versions()!r}")


def deploy():
    if not PENDING_APP.exists():
        return
    run("/bin/chmod", "-R", "a+rX", str(PENDING_APP))
    if identity(PENDING_APP) != identity(APP) or identity(PENDING_APP / ADDON) != identity(APP / ADDON):
        raise ValueError("Pending update has a different signing identity")
    previous = STATE / "MARGIN.previous"
    known = {str(path / ADDON) for path in (APP, PENDING_APP, previous)}
    if not set(registered()) <= known:
        raise ValueError("Found a different installed MARGIN copy")
    if previous.exists():
        unregister(previous)
        shutil.rmtree(previous)
    updated = build_version(PENDING_APP) > build_version(APP)
    if updated:
        swap_apps(APP, PENDING_APP)
    # Hide the retired app before rescanning so Launch Services cannot discover a second .app.
    try:
        unregister(PENDING_APP)
        PENDING_APP.rename(previous)
        register_current((PENDING_APP, previous))
    except BaseException:
        if previous.exists() and not PENDING_APP.exists():
            previous.rename(PENDING_APP)
        if updated:
            swap_apps(APP, PENDING_APP)
            register_current((PENDING_APP, previous))
        raise
    print("Installed MARGIN " + bundle_info(APP)["CFBundleShortVersionString"], flush=True)


def launchd_socket():
    lib = ctypes.CDLL(None)
    activate = lib.launch_activate_socket
    activate.argtypes = (ctypes.c_char_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_int)), ctypes.POINTER(ctypes.c_size_t))
    activate.restype = ctypes.c_int
    descriptors = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    result = activate(SOCKET_NAME.encode(), ctypes.byref(descriptors), ctypes.byref(count))
    if result:
        raise OSError(result, os.strerror(result))
    try:
        if count.value != 1:
            for index in range(count.value):
                os.close(descriptors[index])
            raise ValueError("Expected one loopback socket from launchd")
        fd = descriptors[0]
    finally:
        lib.free.argtypes = (ctypes.c_void_p,)
        lib.free(descriptors)
    return socket.socket(fileno=fd)


def check_and_deploy(config, stamp):
    def record(state):
        write_json(stamp, {"checked_at": time(), "state": state})

    try:
        deploy()
        record("checking")
        tag = latest_release()
        print("Checked upstream: " + tag, flush=True)
        if version(tag[1:]) > build_version(APP)[0]:
            record("building")
            prepare_release(tag, config)
            deploy()
        record("checked")
    except Exception as error:
        record("error")
        print(f"Update stopped: {error}", flush=True)


def service(config, listener=None):
    stamp = STATE / "last-check.json"
    worker = None

    class VisitHandler(BaseHTTPRequestHandler):
        def authorized(self, path):
            return self.path == path and secrets.compare_digest(
                self.headers.get("Authorization", "").encode(), ("Bearer " + config["token"]).encode()
            )

        def do_POST(self):
            nonlocal worker
            if not self.authorized("/visit"):
                self.send_error(403)
                return
            if worker is None or not worker.is_alive():
                worker = Thread(target=check_and_deploy, args=(config, stamp))
                worker.start()
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            if not self.authorized("/status"):
                self.send_error(403)
                return
            last = read_json(stamp) if stamp.exists() else {}
            body = json.dumps({"ok": True, "state": last.get("state"), "pending": PENDING_APP.exists()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    class VisitServer(HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(3)
            return connection, address

    if listener is None:
        listener = launchd_socket()
    with VisitServer(listener.getsockname(), VisitHandler, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = listener
        server.timeout = 1
        while True:
            server.handle_request()
            if worker is None or not worker.is_alive():
                break


def install_agent(config):
    runtime = STATE / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "weather.patch").write_bytes(weather_patch())
    for name in ("update.py", "page.js", "background.js", "popup.js", "SafariWebExtensionHandler.swift"):
        shutil.copyfile(HERE / name, runtime / name)

    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(exist_ok=True)
    plist = agents / (LABEL + ".plist")
    plist.write_bytes(plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [config["python"], str(runtime / "update.py"), "serve"],
        "ThrottleInterval": 1,
        "Sockets": {SOCKET_NAME: {"SockNodeName": "127.0.0.1", "SockServiceName": str(config["port"]),
                                  "SockFamily": "IPv4", "SockType": "stream"}},
        "EnvironmentVariables": {"PATH": str(Path(config["npm"]).parent) + ":/usr/bin:/bin:/usr/sbin:/sbin",
                                 "MARGIN_UPDATER_ROOT": str(ROOT), "GIT_TERMINAL_PROMPT": "0"},
        "StandardOutPath": str(STATE / "update.log"), "StandardErrorPath": str(STATE / "update.log"),
    }))
    scope = f"gui/{os.getuid()}"
    existing = subprocess.run(["/bin/launchctl", "print", scope + "/" + LABEL], capture_output=True)
    if existing.returncode == 0:
        run("/bin/launchctl", "bootout", scope + "/" + LABEL)
    run("/usr/bin/plutil", "-lint", str(plist))
    run("/bin/launchctl", "bootstrap", scope, str(plist))


def install(config):
    source = ROOT / "dist"
    if read_json(source / "manifest.json")["version"] != bundle_info(APP)["CFBundleShortVersionString"]:
        raise ValueError("Build the currently installed MARGIN version before adding the updater")
    if PENDING_APP.exists():
        raise ValueError("An update is already staged")
    build_app(source, read_json(source / "manifest.json")["version"], config)
    install_agent(config)


def stage_verified_dist(config, dist):
    target = read_json(dist / "manifest.json")["version"]
    if version(target) < build_version(APP)[0]:
        raise ValueError("Cannot stage an older release")
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=STATE) as temp:
        candidate = Path(temp) / "MARGIN.app"
        build_app(dist, target, config, destination=candidate)
        service_id = f"gui/{os.getuid()}/{LABEL}"
        run("/bin/launchctl", "bootout", service_id)
        try:
            if PENDING_APP.exists():
                swap_apps(PENDING_APP, candidate)
            else:
                PENDING.mkdir(exist_ok=True)
                candidate.rename(PENDING_APP)
        finally:
            install_agent(config)
    print("Staged MARGIN " + target + " with Safari automatic update status.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "activate", "serve", "stage", "deploy-now"])
    parser.add_argument("--dist", type=Path)
    args = parser.parse_args()
    action = args.action
    if action == "stage" and args.dist is None:
        parser.error("stage requires --dist")
    os.umask(0o077)
    STATE.mkdir(exist_ok=True)
    path = STATE / "config.json"
    if action == "install":
        if not path.exists():
            with HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as reserved:
                port = reserved.server_port
            npm = shutil.which("npm")
            if npm is None:
                raise ValueError("npm is required")
            write_json(path, {"port": port, "token": secrets.token_urlsafe(32), "npm": npm,
                              "python": os.path.realpath(os.sys.executable)})
        install(read_json(path))
    elif action == "activate":
        install_agent(read_json(path))
    elif action == "stage":
        stage_verified_dist(read_json(path), args.dist.resolve())
    elif action == "deploy-now":
        deploy()
    else:
        service(read_json(path))


if __name__ == "__main__":
    main()
