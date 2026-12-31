#!/usr/bin/env sh
# Pre-commit hygiene gate for homelab-monitor-based-phone.
# Blocks staged secrets, credentials, APK binaries, private keys, and personal emails.

set -eu

RED='\033[0;31m'
YELLOW='\033[1;33m'
GREEN='\033[0;32m'
NC='\033[0m'

FAILED=0

# 1. Verify anonymized git author email (prevent personal email leakage)
AUTHOR_EMAIL="$(git config user.email || true)"
AUTHOR_NAME="$(git config user.name || true)"
case "$AUTHOR_EMAIL" in
  *@users.noreply.github.com|*@example.com|*@example.org|*@localhost)
    ;;
  *)
    printf "${RED}[BLOCKED]${NC} Non-anonymized git user.email: '%s'\n" "$AUTHOR_EMAIL"
    printf "Run:\n  git config user.name \"homelab-maintainer\"\n  git config user.email \"noreply@users.noreply.github.com\"\n"
    FAILED=1
    ;;
esac

if [ -z "$AUTHOR_NAME" ]; then
  printf "${RED}[BLOCKED]${NC} git user.name is empty.\n"
  FAILED=1
fi

STAGED_FILES="$(git diff --cached --name-only --diff-filter=ACMR)"

if [ -z "$STAGED_FILES" ]; then
  exit "$FAILED"
fi

# 2. Block forbidden paths/extensions
for f in $STAGED_FILES; do
  case "$f" in
    .env|.env.*)
      if [ "$f" != ".env.example" ]; then
        printf "${RED}[BLOCKED]${NC} Environment secret file staged: %s\n" "$f"
        FAILED=1
      fi
      ;;
    *.apk|*.aab|*.dex|*.jks|*.keystore|*.pem|*.key|*.p12|*.pfx|APK\ Extractor/*|data/*|logs/*|caches/*|snapshots/*|.scratch/*)
      printf "${RED}[BLOCKED]${NC} Forbidden artifact/runtime path staged: %s\n" "$f"
      FAILED=1
      ;;
  esac
done

# 3. Scan staged diff content for high-risk secret patterns
DIFF_ADDED="$(git diff --cached -U0 -- . ':!scripts/pre-commit-secret-check.sh' | grep -E '^\+[^+]' | sed 's/^+//' || true)"

check_pattern() {
  LABEL="$1"
  PATTERN="$2"
  if printf '%s\n' "$DIFF_ADDED" | grep -E -q "$PATTERN"; then
    printf "${RED}[BLOCKED]${NC} Potential %s detected in staged diff!\n" "$LABEL"
    printf '%s\n' "$DIFF_ADDED" | grep -E -n "$PATTERN" | head -n 5
    FAILED=1
  fi
}

check_pattern "private key header" 'BEGIN (RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY'
check_pattern "GitHub token" 'gh[pousr]_[A-Za-z0-9]{20,}'
check_pattern "OpenAI/OpenCode-style secret key" 'sk-[A-Za-z0-9_-]{20,}'
check_pattern "Google API key" 'AIza[0-9A-Za-z_-]{35}'
check_pattern "Telegram bot token" '[0-9]{8,10}:[A-Za-z0-9_-]{35}'
check_pattern "AWS access key" 'AKIA[0-9A-Z]{16}'

# Check for personal email addresses (allow noreply/example/localhost)
EMAIL_HITS="$(printf '%s\n' "$DIFF_ADDED" \
  | grep -E -o '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' \
  | grep -E -v '@(users\.noreply\.github\.com|example\.com|example\.org|localhost|homelab\.local)$' \
  || true)"
if [ -n "$EMAIL_HITS" ]; then
  printf "${RED}[BLOCKED]${NC} Non-placeholder email address detected in staged diff:\n%s\n" "$EMAIL_HITS"
  FAILED=1
fi

# Check for non-placeholder sensitive env assignments in tracked files
SECRET_ASSIGNMENTS="$(printf '%s\n' "$DIFF_ADDED" \
  | grep -E '^\s*(API_BEARER_TOKEN|HOME_WIFI_PASSWORD|CAMERA_PASSWORD|OPENCODE_GO_MODELS_API_KEY|TAILSCALE_AUTHKEY|TELEGRAM_BOT_TOKEN)=' \
  | grep -E -v '=(CHANGE_ME|your_|<your-|placeholder|example|test-|dummy|""|$)' \
  || true)"
if [ -n "$SECRET_ASSIGNMENTS" ]; then
  printf "${RED}[BLOCKED]${NC} Non-placeholder secret assignment detected:\n%s\n" "$SECRET_ASSIGNMENTS"
  FAILED=1
fi

if [ "$FAILED" -ne 0 ]; then
  printf "${YELLOW}Commit aborted by scripts/pre-commit-secret-check.sh.${NC}\n"
  exit 1
fi

printf "${GREEN}[OK]${NC} Pre-commit secret & privacy check passed.\n"
exit 0
