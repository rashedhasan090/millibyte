# millibyte

**Find Kubernetes and Docker Compose memory settings that silently mean something other than what you wrote.**

In Kubernetes, a lowercase `m` suffix means *milli*, one thousandth. So `cpu: 250m` is a quarter of a core, but `memory: 512m` is **0.512 bytes**, not 512 megabytes. The manifest is valid, `kubectl apply` accepts it, and the pod then fails in confusing ways (it cannot even start, or it is OOM-killed immediately). Docker Compose uses the opposite convention: there `512m` really is 512 MiB. Copying a value between the two formats is an easy mistake in either direction.

`millibyte` reads Kubernetes manifests (YAML or JSON) and Compose files offline, works out what each resource quantity actually evaluates to, and reports the ones that are almost certainly typos, with the value they resolve to and a suggested fix.

Pure standard-library Python 3.9+, no dependencies, MIT licensed.

## What's novel

Schema validators (kubeconform, the Compose spec) accept `512m` because it is a syntactically valid quantity, and general-purpose linters such as KubeLinter check whether requests and limits are *set*, not what unit they resolve to. millibyte checks the meaning of the unit, and it knows that the same suffix means different things in different formats:

| rule | severity | meaning |
|------|----------|---------|
| `millibyte` | error | a Kubernetes byte quantity (`memory`, `ephemeral-storage`, PVC `storage`, `hugepages-*`) ends in lowercase `m`, so it is a fraction of a byte. Suggests `Mi` and `M` |
| `tiny-suffix` | error | a byte quantity uses `n` (nano) or `u` (micro) |
| `tiny-bytes` | warn | a byte quantity resolves to less than 1 MiB, for example a bare `memory: 512` (a bare number is bytes) |
| `compose-k8s-unit` | error | a Compose memory value uses a Kubernetes binary unit such as `2Gi`, which Compose does not accept |
| `request-over-limit` | error | a request is larger than its limit, often *because* the limit was written as `512m`. Checked for container requests/limits, LimitRange `defaultRequest`/`default` and `min`/`max`, and Compose `mem_reservation`/`mem_limit` |
| `huge-cpu` | warn | a CPU quantity is 64 cores or more, for example `cpu: 250` where `250m` was meant |
| `invalid-quantity` | error | not a valid quantity at all (`512MiB`, `512MB`) |
| `negative` | error | a negative quantity |

It looks inside containers, init containers and ephemeral containers (including CronJob nesting), PersistentVolumeClaims, LimitRanges and ResourceQuotas, and Compose `mem_limit`, `mem_reservation`, `memswap_limit`, `shm_size` and `deploy.resources`. It understands flow style (`resources: {limits: {memory: 256m}}`), anchors and merge keys, multi-document files, and mixed files where one document is Kubernetes and the next is Compose. Helm `{{ .Values.* }}` placeholders are skipped.

## Install

```sh
pip install git+https://github.com/rashedhasan090/millibyte
# or run from a clone without installing
python3 -m millibyte deploy.yaml
```

## Usage

```sh
millibyte deploy.yaml docker-compose.yml   # files
millibyte k8s/                            # every .yaml/.yml/.json under a directory
millibyte deploy.yaml --json              # machine-readable
millibyte deploy.yaml --fail-on warn      # also fail on warnings (default: error)
millibyte deploy.yaml --fail-on none      # always exit 0
millibyte file.yaml --format compose      # force a format instead of detecting it
millibyte deploy.yaml --ignore huge-cpu   # hide a rule (repeatable)
millibyte deploy.yaml --tiny 64Mi         # change the tiny-bytes threshold
```

Exit codes: 0 no findings at the `--fail-on` level, 1 findings, 2 a file could not be read.

## Demo

```console
$ millibyte examples/deployment.yaml
examples/deployment.yaml:14: error millibyte initContainer 'migrate'.limits.memory is '256m' = 0.256 bytes; lowercase m means milli (1/1000) in Kubernetes, not mega. Did you mean 256Mi (256 MiB) or 256M (244.14 MiB)?
examples/deployment.yaml:20: warn huge-cpu container 'api'.requests.cpu is '250' = 250 cores. Did you mean 250m (250 millicores)?
examples/deployment.yaml:20: error request-over-limit container 'api' requests.cpu '250' is larger than limits.cpu '1' (line 23); Kubernetes rejects this
examples/deployment.yaml:21: error request-over-limit container 'api' requests.memory '128Mi' is larger than limits.memory '512m' (line 24); Kubernetes rejects this
examples/deployment.yaml:24: error millibyte container 'api'.limits.memory is '512m' = 0.512 bytes; lowercase m means milli (1/1000) in Kubernetes, not mega. Did you mean 512Mi (512 MiB) or 512M (488.28 MiB)?
1 file: 4 error, 1 warn

$ millibyte examples/compose.yaml
examples/compose.yaml:5: error request-over-limit service 'web' mem_reservation '1g' is larger than mem_limit '512m' (line 4)
examples/compose.yaml:12: error compose-k8s-unit service 'db' deploy.resources.limits.memory is '2Gi'; Compose does not accept the Kubernetes binary unit 'Gi'. Use 2g instead
examples/compose.yaml:17: warn tiny-bytes service 'cache' mem_limit is '256' = 256 bytes; in Compose a bare number is bytes. Did you mean 256m?
1 file: 2 error, 1 warn

$ millibyte examples/quota.yaml
examples/quota.yaml:7: error millibyte ResourceQuota.hard.memory is '8m' = 0.008 bytes; lowercase m means milli (1/1000) in Kubernetes, not mega. Did you mean 8Mi (8 MiB) or 8M (7.63 MiB)?
examples/quota.yaml:18: error millibyte LimitRange[Container].default.memory is '512m' = 0.512 bytes; lowercase m means milli (1/1000) in Kubernetes, not mega. Did you mean 512Mi (512 MiB) or 512M (488.28 MiB)?
examples/quota.yaml:20: error request-over-limit LimitRange[Container] defaultRequest.memory '256Mi' is larger than default.memory '512m' (line 18); Kubernetes rejects this
1 file: 3 error, 0 warn

$ millibyte examples/pod.json
examples/pod.json:10: error millibyte container 'worker'.limits.memory is '1m' = 0.001 bytes; lowercase m means milli (1/1000) in Kubernetes, not mega. Did you mean 1Mi (1 MiB) or 1M (976.56 KiB)?
1 file: 1 error, 0 warn
```

Note that `mem_limit: 512m` in the Compose example is fine, because in Compose `m` means mebibytes.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## Limitations

- The YAML reader covers the subset used by manifests and Compose files. It is not a full YAML 1.2 implementation.
- Rendered Helm output can be checked, but unrendered templates with control structures (`{{ if }}`) are not parsed as templates.
- `tiny-bytes` and `huge-cpu` are heuristics; tune them with `--tiny` and `--cpu-cores`, or hide them with `--ignore`.

## License

MIT, copyright (c) 2026 Rashed Hasan.
