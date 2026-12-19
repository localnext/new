# yozora-data

Nightly pipeline: download every upstream feed, merge, publish as GitHub Releases.

    fetch (parallel, conditional GET, cached)  ->  build (sqlite + zstd + diff)  ->  release

## Layout

    .github/workflows/nightly-data.yml   schedule, manual dispatch and push trigger
    scripts/fetch.py                     downloads every source in sources.yaml
    scripts/build.py                     merges feeds into dist/ (public) and dist-private/
    sources.yaml                         one entry per upstream feed
    requirements.txt

## Releases

* `data-YYYY-MM-DD`  immutable nightly, newest 14 kept
* `latest-data`      rolling release with a stable URL
* Assets: `yozora.sqlite.zst`, `raw-<source>.json.zst`, `changes.json`, `manifest.json`, `NOTES.md`
* A release is published only when a redistributable source changed (`inputs_digest` in `manifest.json`).

## Triggers

* nightly at 02:17 UTC
* manual run from the Actions tab (`force` rebuilds and publishes even if nothing changed)
* every push to `main` or `master` that touches the workflow, `scripts/`, `sources.yaml` or `requirements.txt`, which also forces a build, so the first upload runs the pipeline immediately

## Consume

    curl -L https://github.com/OWNER/yozora-data/releases/download/latest-data/manifest.json
    curl -L -O https://github.com/OWNER/yozora-data/releases/download/latest-data/yozora.sqlite.zst
    zstd -d yozora.sqlite.zst

Assets named `*.partNNN` must be concatenated in order before `zstd -d`.

## Secrets and variables

* `SIMKL_CLIENT_ID` (secret, optional): without it the two Simkl sources are skipped
* `PRIVATE_RELEASE_REPO` (variable, optional) and `PRIVATE_REPO_TOKEN` (secret): publish the full bundle, including restricted-license sources, to a private repo

## sources.yaml fields

* `id` unique name, also the raw file name
* `url` may contain `${ENV_VAR}`; the source is skipped when the variable is empty
* `ext` file extension, default `json`
* `license`, `attribution` copied into `NOTES.md`
* `redistribute: true` allows the source into the public bundle, `false` keeps it in the private bundle only
* `required: false` means a failure never fails the nightly run

Adding a plain download needs no code change. A source that needs parsing also needs a loader in `scripts/build.py`.

## Notes

* The public bundle is derived from AnimeAPI data licensed ODbL-1.0 + DbCL-1.0, so the published database stays under the same terms with attribution.
* GitHub pauses scheduled workflows in a public repository after 60 days without repository activity. Re-enable it from the Actions tab or push a commit.
