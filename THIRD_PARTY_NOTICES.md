# Third-party components

## Slurm 25.11.9

[Upstream source](https://download.schedmd.com/slurm/slurm-25.11.9.tar.bz2) · [Project](https://github.com/SchedMD/slurm/tree/slurm-25-11-9-1) · [COPYING](slurm/COPYING) · [DISCLAIMER](slurm/DISCLAIMER)

The patch is specific to Slurm 25.11.9 and the three upstream files under `src/plugins/select/cons_tres` named `job_resources.c`, `job_test.c` and `select_cons_tres.c`. Their notices offer GPL version 2 or later and carry file-specific exceptions. Keep those notices, dates and disclaimers with derivatives. The Slurm systemd units in this tree derive from upstream service templates. The selection headers and the controller probe are kept with the GPL integration. No prebuilt Slurm library or plugin is shipped. If distributing binaries, provide the corresponding source, configuration and build scripts in accordance with the applicable GPL terms.

Recorded SHA-256 of the downloaded tarball

```
d238138c6c029045f3764b75f142171266992d07f47970e089fae386b1031cdb
```

Verify the provenance of any upstream download independently. Place the tarball outside this tree. Use a clean working directory and an unprivileged account.

```sh
src="$HOME/.cache/lab-slurm/slurm-25.11.9.tar.bz2"
python3 -B tools/dependencies.py build --archive "$src"
out=$(mktemp -d)
python3 -B tools/lab.py build --upstream "$src" --out "$out/verify" --jobs 2
(cd "$out/verify" && sha256sum -c SHA256SUMS)
```

The build extracts a verified clean source tree outside the project, applies the patch without fuzz, copies the extension headers, and builds seven native targets. This compilation check disables MUNGE and HDF5 in the temporary build. Production Slurm must be built with the correct authentication, cgroups, accounting, NVML and other site capabilities. Rebuild against that exact ABI. Do not use test binaries on live controllers.

## External dependencies

| Dependency | Provisioning |
|---|---|
| NVIDIA driver, CUDA, NVML, MPS | Acquire from NVIDIA under the applicable [CUDA terms](https://docs.nvidia.com/cuda/eula/index.html). No binaries, SDK, firmware or driver libraries are included. |
| Python and cryptography | Build tooling uses Python 3.11.4+ and the standard library. Existing node programs require the platform Python, including the crypt module on controllers and [cryptography](https://cryptography.io/en/latest/). Use system Python 3.10 or 3.11 for controllers. |
| MUNGE, MariaDB, NFS, systemd, OpenSSH, ACL and network utilities | Install from the target OS. Configuration samples do not include vendor programs. |
| Slurm headers and libraries | Obtained from the pinned upstream tarball, not exported by the source packager. |

Run `python3 -B tools/dependencies.py runtime` and `python3 -B tools/dependencies.py gpu` on intended hosts as advisory checks. They check presence only. GPU execution, authentication and operational readiness require separate testing.
