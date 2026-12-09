#!/bin/bash
# Re-apply the WhatsApp library fix on the Air (owner approved 25.11.2026, SYSTEM.md H-54). Run it when
# `hub_health().selfcheck.library_fix_present` is false, for example after an `npm install` in ~/whatsapp-bridge.
#
# What it does: puts whatsapp-web.js 1.34.8 from npm in place and copies in the ONE upstream commit after it
# (wwebjs/whatsapp-web.js 38eb45b, "fix: Socket", src/Client.js only), checked by sha256. The library as it was is
# kept in ~/whatsapp-bridge/.lib-backup/. It does NOT restart the bridge and does not touch the WhatsApp session:
# the new file is used from the bridge's next start. Restart the bridge only while the owner is reachable (a restart
# can end in a re-link by pairing code).
#
# When upstream publishes a release that contains the fix: install that release instead and delete this note.
set -u
umask 077
export PATH="$PATH:/opt/homebrew/bin"
cd ~/whatsapp-bridge || exit 1
WANT=0302004356aa84cf11fe876983a7b7102a6567463ef4d7da0ac96c76480b41be
M=38eb45b2759450cc6fccb6a7a3f2cbc3bdb87db2
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
mkdir -p .lib-backup
cp -R node_modules/whatsapp-web.js ".lib-backup/whatsapp-web.js-$(node -p "require('./node_modules/whatsapp-web.js/package.json').version")-$(date +%Y%m%d%H%M)"
(cd "$d" && npm pack whatsapp-web.js@1.34.8 --silent >/dev/null 2>&1 && tar -xzf whatsapp-web.js-1.34.8.tgz) || { echo "ABORT: could not fetch 1.34.8 from npm"; exit 1; }
[ "$(node -p "require('$d/package/package.json').version")" = "1.34.8" ] || { echo "ABORT: wrong package version"; exit 1; }
curl -sfL -m 30 "https://raw.githubusercontent.com/wwebjs/whatsapp-web.js/$M/src/Client.js" -o "$d/Client.js" || { echo "ABORT: could not fetch the fixed file"; exit 1; }
[ "$(shasum -a 256 "$d/Client.js" | cut -d' ' -f1)" = "$WANT" ] || { echo "ABORT: the fixed file's checksum differs"; exit 1; }
node --check "$d/Client.js" || { echo "ABORT: the fixed file does not parse"; exit 1; }
rsync -a "$d/package/" node_modules/whatsapp-web.js/
cp "$d/Client.js" node_modules/whatsapp-web.js/src/Client.js
node -e "const w=require('whatsapp-web.js'); console.log('library:', require('whatsapp-web.js/package.json').version, '| fix in place:', require('fs').readFileSync('node_modules/whatsapp-web.js/src/Client.js','utf8').includes('WAWebBackendEventBus'))"
