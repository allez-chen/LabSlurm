import subprocess as s, os, time, shutil, signal, pwd, sys, tempfile
from pathlib import Path as P

# Run only inside a disposable, loopback-only user/network namespace.
# The parent harness passes a local, unprivileged package tree.
ROOT = P(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from galera_bundle import generate
from types import SimpleNamespace

tree = P(sys.argv[1]).resolve()
if (
    __name__ != "__main__"
    or os.getuid() == 0
    or not __debug__
    or __import__("socket").if_nameindex() != [(1, "lo")]
):
    raise SystemExit("Require separate loopback-only user and network namespaces")
sandbox = tempfile.TemporaryDirectory()
d = P(sandbox.name)
os.chdir(d)
(d / "bin").symlink_to(tree, target_is_directory=True)
user = pwd.getpwuid(os.getuid()).pw_name
generate(
    [
        SimpleNamespace(slot=role, hostname=role, ip=f"127.0.0.{i}")
        for i, role in enumerate(("head", "standby", "worker"), 1)
    ],
    d / "ha",
)
s.run(["ip", "link", "set", "lo", "up"], check=True)
assert os.getuid() != 0 and __import__("socket").if_nameindex() == [(1, "lo")]
os.environ.update(
    PATH=f"{d}/bin/usr/bin:{d}/bin/usr/sbin:/usr/bin:/bin",
    LD_LIBRARY_PATH=f"{d}/bin/usr/lib/x86_64-linux-gnu",
)


def go(cmd):
    return s.check_output(cmd, stderr=s.STDOUT, text=True, timeout=12).strip()


go(
    [
        "mariadb-install-db",
        "--no-defaults",
        f"--basedir={d}/bin/usr",
        f"--datadir={d}/seed",
        "--auth-root-authentication-method=socket",
        "--skip-test-db",
    ]
)
go(
    [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "ca.key",
        "-out",
        "ca.pem",
        "-days",
        "1",
        "-subj",
        "/CN=test-ca",
    ]
)
go(
    [
        "openssl",
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "db.key",
        "-out",
        "db.csr",
        "-subj",
        "/CN=localhost",
    ]
)
P("ext").write_text("subjectAltName=IP:127.0.0.1,IP:127.0.0.2,IP:127.0.0.3,IP:127.0.0.4\n")
go(
    [
        "openssl",
        "x509",
        "-req",
        "-in",
        "db.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-out",
        "db.pem",
        "-days",
        "1",
        "-extfile",
        "ext",
    ]
)
tls = (
    f"socket.ssl=yes;socket.ssl_ca={d}/ca.pem;socket.ssl_cert={d}/db.pem;socket.ssl_key={d}/db.key;"
)
P("probe.cnf").write_text(
    f"[client]\nuser=fixture\nssl-ca={d}/ca.pem\nssl-cert={d}/db.pem\nssl-key={d}/db.key\n"
)
chs = []


def launch(cmd, name):
    fh = open(name + ".log", "w")
    p = s.Popen(cmd, stdout=fh, stderr=fh, start_new_session=True)
    chs.append(p)
    return p


def stop(p, sig=signal.SIGTERM):
    if p.poll() == None:
        p.send_signal(sig)
        try:
            p.wait(6)
        except s.TimeoutExpired:
            p.kill()
            p.wait()


def db(i, seed=False):
    base = d / f"db{i}"
    args = [
        "mariadbd",
        "--no-defaults",
        "--user=" + user,
        f"--basedir={d}/bin/usr",
        f"--socket={d}/{i}.sock",
        f"--datadir={base}",
        f"--pid-file={base}/pid",
        "--bind-address=127.0.0." + str(i),
        "--port=3306",
        "--server-id=" + str(i),
        "--binlog-format=ROW",
        "--innodb-autoinc-lock-mode=2",
        "--innodb-buffer-pool-size=48M",
        "--performance-schema=off",
        "--wsrep-on=ON",
        f"--wsrep-provider={d}/bin/usr/lib/galera/libgalera_smm.so",
        "--wsrep-cluster-name=lab-accounting",
        "--wsrep-node-name=db" + str(i),
        "--wsrep-node-address=127.0.0." + str(i),
        "--wsrep-cluster-address=gcomm://127.0.0.1,127.0.0.2",
        f"--ssl-ca={d}/ca.pem",
        f"--ssl-cert={d}/db.pem",
        f"--ssl-key={d}/db.key",
        "--require-secure-transport=ON",
        "--wsrep-provider-options="
        + tls
        + "gmcast.listen_addr=tcp://127.0.0."
        + str(i)
        + ":4567;ist.recv_addr=127.0.0."
        + str(i)
        + ":4568;gcache.size=16M;pc.ignore_quorum=false;pc.ignore_sb=false",
        "--wsrep-sst-method=rsync",
        "--wsrep-sst-receive-address=127.0.0." + str(i) + ":4444",
    ]
    if seed:
        args += ["--wsrep-new-cluster"]
    return launch(args, "init" if seed else "m" + str(i))


def query(i, q):
    return go(
        [
            "mariadb",
            "--no-defaults",
            "-u" + user,
            "--socket=" + str(d / f"{i}.sock"),
            "-BN",
            "-e",
            q,
        ]
    )


def wait(fn, delay=26):
    end = time.time() + delay
    while time.time() < end:
        try:
            if fn():
                return
        except (OSError, s.SubprocessError):
            pass
        time.sleep(0.4)
    raise TimeoutError(fn)


def prox(q):
    return go(
        [
            "mariadb",
            f"--defaults-file={d}/probe.cnf",
            "--ssl-verify-server-cert",
            "--host=127.0.0.1",
            "--port=13306",
            "--user=fixture",
            "-BN",
            "-e",
            q,
        ]
    )


def size(i, n):
    return query(i, "show status like 'wsrep_cluster_size'").endswith(str(n)) and query(
        i, "show status like 'wsrep_ready'"
    ).endswith("ON")


try:
    for i in ("db1", "db2"):
        assert not P(i).exists()
    shutil.copytree("seed", "db1")
    a = db(1, True)
    wait(lambda: size(1, 1))
    print("seed ready")
    query(
        1,
        "CREATE DATABASE slurm_acct_db;CREATE TABLE slurm_acct_db.cluster_table(id int primary key); INSERT INTO slurm_acct_db.cluster_table VALUES(1);CREATE USER fixture@'%' REQUIRE X509;GRANT SELECT,INSERT ON slurm_acct_db.* TO fixture@'%';",
    )
    stop(a)
    shutil.copytree("db1", "db2")
    a = db(1, True)
    wait(lambda: size(1, 1))
    b = db(2)
    wait(lambda: size(2, 2))
    print("two members")
    cfg = (d / "ha/worker/garbd.cfg").read_text().replace("/etc/lab-accounting", str(d))
    P("garbd.cfg").write_text(cfg.replace("galera.pem", "db.pem").replace("galera.key", "db.key"))
    g = launch(["garbd", "--cfg", str(d / "garbd.cfg")], "arb")
    wait(lambda: size(1, 3))
    print("arbiter voting")
    code = (
        (ROOT / "tools/galera_check.py")
        .read_text()
        .replace("/usr/bin/mariadb", str(d / "bin/usr/bin/mariadb"))
        .replace("/etc/lab-accounting/probe.cnf", str(d / "probe.cnf"))
    )
    # No production credentials, synthetic database in its own namespace.
    P("testcheck").write_text(code)
    P("testcheck").chmod(0o755)
    cfg = (
        (d / "ha/head/haproxy.cfg")
        .read_text()
        .replace("/etc/lab-accounting/galera_check.py", str(d / "testcheck"))
    )
    P("trial.cfg").write_text(cfg)
    proxy = launch(["haproxy", "-db", "-f", "trial.cfg"], "router")
    time.sleep(10)
    wait(lambda: prox("select @@server_id") == "1", 5)
    print(
        "through proxy",
        prox("SELECT @@server_id;INSERT INTO slurm_acct_db.cluster_table VALUES(2)"),
    )
    wait(lambda: query(2, "select count(*) from slurm_acct_db.cluster_table") == "2")
    start = time.monotonic()
    stop(a, signal.SIGKILL)
    wait(lambda: size(2, 2) and prox("select @@server_id") == "2", 35)
    print("failover seconds", round(time.monotonic() - start, 1))
    assert "1,2,3" == prox(
        "INSERT INTO slurm_acct_db.cluster_table VALUES(3);SELECT group_concat(id ORDER BY id) FROM slurm_acct_db.cluster_table"
    )
    print("verified replicated rows and new write")
    stop(g, signal.SIGKILL)
    wait(lambda: not size(2, 2), 35)
    time.sleep(9)
    try:
        prox("INSERT INTO slurm_acct_db.cluster_table VALUES(4)")
    except s.CalledProcessError:
        print("quorum loss: connection blocked")
    else:
        raise AssertionError("no quorum")
finally:
    for p in reversed(chs):
        stop(p)
    for path in d.glob("*.log"):
        if path.name == "router.log" or sys.exc_info()[0]:
            print(path.name, path.read_text(errors="replace")[-700:])
    os.chdir(ROOT)
    sandbox.cleanup()
