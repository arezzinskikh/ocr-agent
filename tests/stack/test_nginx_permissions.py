"""The 403 Forbidden regression: site files on the host are mode 600/700 (editors, sync tools, Claude all
produce that) and nginx's worker is a different user. The compose `command` must make them readable.

Reproduces it with a real nginx whose worker runs as `nobody`, and runs the EXACT command from docker-compose.yml.
Skipped unless nginx is installed and we are root (so we can switch the worker user).
"""
import grp
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import urllib.request
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
NGINX = shutil.which("nginx") or "/usr/sbin/nginx"
pytestmark = pytest.mark.skipif(not Path(NGINX).exists() or os.geteuid() != 0, reason="needs nginx and root")


def worker_user():
    for name in ("www-data", "nginx", "nobody"):
        try:
            u = pwd.getpwnam(name)
            return f"{name} {grp.getgrgid(u.pw_gid).gr_name}"
        except KeyError:
            continue
    pytest.skip("no unprivileged user to run the nginx worker as")


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def make_private_copy(dst):
    shutil.copytree(ROOT / "site" / "dist", dst)
    for p in [dst, *dst.rglob("*")]:
        p.chmod(0o700 if p.is_dir() else 0o600)       # what the host really has


def run_nginx(sandbox, root_dir, pre_cmd=""):
    port = free_port()
    conf = sandbox / "nginx.conf"
    conf.write_text(f"""user {worker_user()};
daemon off;
error_log {sandbox}/err.log info;
pid {sandbox}/n.pid;
events {{}}
http {{
  include /etc/nginx/mime.types;
  access_log off;
  client_body_temp_path {sandbox}/t1; proxy_temp_path {sandbox}/t2; fastcgi_temp_path {sandbox}/t3; uwsgi_temp_path {sandbox}/t4; scgi_temp_path {sandbox}/t5;
  server {{ listen {port}; root {root_dir}; index index.html; location / {{ try_files $uri $uri/ =404; }} }}
}}
""")
    for i in range(1, 6):
        (sandbox / f"t{i}").mkdir(); (sandbox / f"t{i}").chmod(0o777)
    p = subprocess.Popen(["sh", "-c", f"{pre_cmd} exec {NGINX} -c {conf}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close(); break
        except OSError:
            time.sleep(0.1)
    return p, port


def status(port, path):
    try:
        return urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.fixture
def sandbox():
    d = Path(tempfile.mkdtemp()); d.chmod(0o755)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_unreadable_host_files_do_give_403_without_the_fix(sandbox):
    """Control: proves the test reproduces the user's problem."""
    make_private_copy(sandbox / "src")
    p, port = run_nginx(sandbox, sandbox / "src")
    try:
        assert status(port, "/") == 403
    finally:
        p.terminate(); p.wait(5)


def test_compose_command_makes_private_files_servable(sandbox):
    import yaml
    cmd = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["nginx"]["command"]
    assert cmd[:2] == ["sh", "-c"]
    script = cmd[2]
    src, dst = sandbox / "src", sandbox / "served"
    make_private_copy(src)
    pre = re.sub(r"exec nginx.*$", "", script.replace("/site-src", str(src)).replace("/usr/share/nginx/site", str(dst)))
    p, port = run_nginx(sandbox, dst, pre_cmd=pre)
    try:
        for path, expect in [("/", 200), ("/en/", 200), ("/styles.css", 200), ("/app.js", 200), ("/assets/sample-invoice.png", 200)]:
            assert status(port, path) == expect, path
    finally:
        p.terminate(); p.wait(5)
    assert not (stat.S_IMODE((src / "index.html").stat().st_mode) & 0o044), "the host files must stay untouched"
