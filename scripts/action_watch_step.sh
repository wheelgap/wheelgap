# The Action's watch input (#969): action.yml's "Watch for fixes" step runs this file with `bash -eo pipefail`, as
# GitHub runs a `run:` block, with the inputs and event fields in WHEELGAP_* variables (through env only: never
# interpolated into the script). It checks the lockfile with --fix, and opens, edits, reopens or closes one issue in
# this repository (scripts/action_watch.py decides which, and writes it). It never comments.
set +e -f  # no globbing when args are split below
token=$WHEELGAP_TOKEN
unset WHEELGAP_TOKEN  # only gh gets the token, not wheelgap or Python
# fail's messages are fixed text: they never quote args or anything else from the checkout.
fail() { echo "::error::wheelgap: $1"; exit 2; }
watch=$(printf '%s' "${WHEELGAP_WATCH:-}" | tr '[:upper:]' '[:lower:]')
[ "$watch" = true ] || fail "watch must be true or false"
dry=$(printf '%s' "${WHEELGAP_DRY_RUN:-}" | tr '[:upper:]' '[:lower:]')
case "$dry" in
  true) ;;
  false | "") dry= ;;
  *) fail "dry-run must be true or false" ;;
esac
[ -z "$WHEELGAP_COMPARE_TO" ] || fail "watch can't be combined with compare-to; watch checks the lockfile on a schedule"
[ -z "$WHEELGAP_DIST" ] || fail "watch can't be combined with dist; dist checks a release, not a lockfile"
case "$(printf '%s' "${WHEELGAP_LOCKDOWN:-}" | tr '[:upper:]' '[:lower:]')" in
  false | "") ;;
  *) fail "watch can't be combined with lockdown; run lockdown on pull requests and watch on a schedule, in two steps" ;;
esac
# A pull request's lockfile isn't the project's, and its token can't write issues anyway.
case "$WHEELGAP_EVENT" in
  schedule | workflow_dispatch | push) ;;
  *) fail "watch runs on schedule, workflow_dispatch or push events, not on pull requests" ;;
esac
author=$WHEELGAP_COMMENT_AUTHOR
[ -z "$author" ] || [[ "$author" =~ ^[A-Za-z0-9_-]+(\[bot\])?$ ]] \
  || fail "comment-author must be a GitHub login, such as my-app[bot]"
[[ "${GITHUB_REPOSITORY:-}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "GITHUB_REPOSITORY isn't owner/name"
set -- $WHEELGAP_ARGS
# The Action adds --fix, --json and --exit-zero itself; these would change what the report says. argparse also takes
# any unambiguous abbreviation (--fa for --fail-on), so an option that starts one of these names is refused too, but
# not one that only shares a start with it (--distro).
for arg in "$@"; do
  opt=${arg%%=*}
  [[ "$opt" == --?* ]] || continue
  for name in --json --markdown --lockdown --lockdown-format --write --write-constraints --dist --exit-zero --fail-on; do
    [[ "$name" == "$opt"* ]] \
      && fail "with watch: true, args can't set --json, --markdown, --lockdown, --write, --dist, --exit-zero or --fail-on"
  done
done
lockfile=${1:-}
case "$lockfile" in
  "" | -* | /* | diff) fail "args must start with the lockfile's path in the checkout, e.g. uv.lock -p 3.15" ;;
esac
shift
[ -f "$lockfile" ] || fail "args must start with the lockfile's path in the checkout, and that file must exist"
lockfile=${lockfile#./}
sha='^[0-9a-f]{40}([0-9a-f]{24})?$'
head=$GITHUB_SHA
[[ "$head" =~ $sha ]] || head=
py=
for candidate in python3 python; do
  "$candidate" -c "import sys; sys.exit(sys.version_info < (3, 9))" 2>/dev/null && py=$candidate && break
done
[ -n "$py" ] || fail "needs Python 3.9 or later on PATH"
helper=$GITHUB_ACTION_PATH/scripts/action_watch.py
dir=$(mktemp -d "${RUNNER_TEMP:-/tmp}/wheelgap-watch.XXXXXX")
# The token goes only to this server, and only over https.
server=${GITHUB_SERVER_URL:-https://github.com}
if [[ "$server" =~ ^https://([A-Za-z0-9.-]+(:[0-9]+)?)/?$ ]]; then
  server=${BASH_REMATCH[1]}
else
  fail "GITHUB_SERVER_URL isn't an https URL, so the issue can't be read or written"
fi
[ -n "$token" ] || fail "watch needs github-token to read and write the issue"

# The Action's flags go first, so a `--` in args can't turn them into package names. wheelgap's stderr quotes the
# lockfile, so it reaches the log only with anything the runner would read as a workflow command defused.
pipx run --spec "$GITHUB_ACTION_PATH" wheelgap --fix --json --exit-zero "$lockfile" "$@" \
  > "$dir/report.json" 2> "$dir/report.err"
code=$?
"$py" "$GITHUB_ACTION_PATH/scripts/action_compare.py" log "$dir/report.err" \
  || echo "::error::wheelgap: couldn't show wheelgap's messages"

# gh's output stays out of the log (an issue's body quotes the lockfile), and its errors are only searched for the
# HTTP status.
gh_() { GH_HOST=$server GH_TOKEN=$token GH_ENTERPRISE_TOKEN=$token gh "$@" 2>> "$dir/gh.err"; }
gh_failed() {
  status=$(grep -oE 'HTTP [0-9]{3}' "$dir/gh.err" 2>/dev/null | tail -n 1)
  if [ "$status" = "HTTP 403" ]; then
    fail "couldn't $1 (HTTP 403): the workflow needs permissions: issues: write"
  fi
  fail "couldn't $1${status:+ ($status)}"
}
: > "$dir/gh.err"
# Only the token's own issues are read and written: comment-author, else a personal token's user, else the
# GITHUB_TOKEN's bot.
me=$author
if [ -z "$me" ]; then
  me=$(gh_ api user --jq .login)
  [[ "$me" =~ ^[A-Za-z0-9_-]+$ ]] || me='github-actions[bot]'
fi
: > "$dir/gh.err"  # a personal token's lookup above may have failed; that's not this request's status
creator=${me//\[/%5B}
creator=${creator//\]/%5D}
gh_ api --paginate "repos/$GITHUB_REPOSITORY/issues?state=all&creator=$creator&per_page=100" > "$dir/issues.json" \
  || gh_failed "list this repository's issues, so none was opened"

action=$("$py" "$helper" plan --report "$dir/report.json" --exit-code "$code" --lockfile "$lockfile" \
  --issues "$dir/issues.json" --login "$me" --head "$head" --markdown "$dir/summary.md" \
  --payload "$dir/issue.json" ${dry:+--dry-run})
result=$?
if [ "$WHEELGAP_SUMMARY" = "true" ] && [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ -f "$dir/summary.md" ]; then
  cat "$dir/summary.md" >> "$GITHUB_STEP_SUMMARY"
fi
[ "$result" -eq 0 ] || exit 2
echo "issue=$dir/issue.json" >> "$GITHUB_OUTPUT"
[ -n "$dry" ] && exit 0
case "$action" in
  none) ;;
  create)
    number=$(gh_ api -X POST "repos/$GITHUB_REPOSITORY/issues" --input "$dir/issue.json" --jq .number) \
      || gh_failed "open the issue"
    [[ "$number" =~ ^[0-9]+$ ]] && echo "::notice::wheelgap: opened issue #$number"
    ;;
  "edit "* | "reopen "* | "close "*)
    id=${action#* }
    [[ "$id" =~ ^[0-9]+$ ]] || fail "the watch helper named no issue"
    gh_ api -X PATCH "repos/$GITHUB_REPOSITORY/issues/$id" --input "$dir/issue.json" > /dev/null \
      || gh_failed "update issue #$id"
    case "${action%% *}" in
      edit) did=edited ;;
      reopen) did=reopened ;;
      *) did=closed ;;
    esac
    echo "::notice::wheelgap: $did issue #$id"
    ;;
  *) fail "the watch helper gave no answer" ;;
esac
exit 0
