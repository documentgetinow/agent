#!/bin/bash
set -euo pipefail
umask 077
if [ "$EUID" -ne 0 ]; then exec sudo /bin/bash "$0"; fi
export NIZLO_ENROLLMENT_TOKEN='c84_DoVqNh-ohHUS2F0VzdzbPQbwsDXOWK6NDSWgpMbk3j8'
export NIZLO_INSTALL_RUSTDESK='1'
case "$(uname -m)" in
  arm64) export NIZLO_MAC_AGENT_URL='https://app.nizlo.com/api/downloads/agent/macos-arm64'; export NIZLO_MAC_AGENT_SHA256='7c53a4862a33506ff82c533aa0e0a429d7b28152902ba893a8b227fd813509e9' ;;
  x86_64) export NIZLO_MAC_AGENT_URL='https://app.nizlo.com/api/downloads/agent/macos-x64'; export NIZLO_MAC_AGENT_SHA256='fcd884b93ee520fd036dcf9fd01686ca26558a1cde1a09e2a57b9446450024dc' ;;
  *) echo 'Unsupported Mac architecture.' >&2; exit 2 ;;
esac
#!/bin/bash
set -euo pipefail
umask 077

# The downloaded panel setup elevates once before entering this script. Keep
# the token in the process environment rather than a command-line argument.
if [ "$EUID" -ne 0 ]; then echo 'Run the Nizlo setup as administrator.' >&2; exit 1; fi

: "${NIZLO_ENROLLMENT_TOKEN:?set the customer-scoped enrollment token}"
: "${NIZLO_MAC_AGENT_URL:?set the authenticated Nizlo package URL}"
: "${NIZLO_MAC_AGENT_SHA256:?set the approved package SHA-256}"
case "$NIZLO_MAC_AGENT_SHA256" in *[!0-9a-fA-F]*|'') echo 'invalid SHA-256' >&2; exit 2;; esac
if [ "${#NIZLO_MAC_AGENT_SHA256}" -ne 64 ]; then echo 'invalid SHA-256' >&2; exit 2; fi

temporary="$(mktemp -d /tmp/nizlo-agent.XXXXXX)"
trap 'rm -rf "$temporary"' EXIT
package="$temporary/NizloAgent.pkg"
case "$NIZLO_MAC_AGENT_URL" in https://app.nizlo.com/api/downloads/agent/macos-*) ;; *) echo 'Invalid Nizlo download URL.' >&2; exit 2;; esac
case "$NIZLO_ENROLLMENT_TOKEN" in *[!A-Za-z0-9_-]*|'') echo 'Invalid enrollment token.' >&2; exit 2;; esac
# curl reads the secret header from a protected file, not the process list.
printf 'X-Enrollment-Token: %s\n' "$NIZLO_ENROLLMENT_TOKEN" > "$temporary/headers"
curl --fail --proto '=https' --tlsv1.2 -H "@$temporary/headers" "$NIZLO_MAC_AGENT_URL" -o "$package"
actual="$(shasum -a 256 "$package" | awk '{print $1}')"
if [ "$actual" != "$(printf '%s' "$NIZLO_MAC_AGENT_SHA256" | tr '[:upper:]' '[:lower:]')" ]; then echo 'Nizlo package integrity check failed' >&2; exit 3; fi
spctl --assess --type install "$package"
installer -pkg "$package" -target /
binary='/Library/PrivilegedHelperTools/com.nizlo.agent/Nizlo.Agent.Mac'
codesign --verify --strict -R='anchor apple generic and certificate leaf[subject.OU] = "2B6746PVGB"' "$binary"
# Stock RustDesk is a separately configured optional second client.
if [ "${NIZLO_INSTALL_RUSTDESK:-0}" = '1' ]; then
  /usr/bin/env -u NIZLO_ENROLLMENT_TOKEN /bin/bash /Library/PrivilegedHelperTools/com.nizlo.agent/install-rustdesk.sh
fi
export NIZLO_ENROLLMENT_TOKEN
"$binary" --server-url https://app.nizlo.com --enroll-only
unset NIZLO_ENROLLMENT_TOKEN
rm -f "$temporary/headers"
/bin/bash /Library/PrivilegedHelperTools/com.nizlo.agent/start-agent.sh
echo 'Nizlo Mac Agent installed and enrolled.'

