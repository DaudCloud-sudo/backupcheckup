# The terminal part of the demo video. Build everything: ./demo/make-video.sh
Output demo/out/terminal.mp4
Require restic
Require podman
Require backupcheckup

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 18
Set Width 1280
Set Height 720
Set Padding 26
Set WindowBar Colorful
Set Framerate 25
Set TypingSpeed 32ms
Set Theme { "name": "BackupCheckup", "black": "#161b22", "red": "#ff6b61", "green": "#3ddc84", "yellow": "#e3b341", "blue": "#58a6ff", "magenta": "#bc8cff", "cyan": "#56d4dd", "white": "#e6edf3", "brightBlack": "#8b949e", "brightRed": "#ff6b61", "brightGreen": "#3ddc84", "brightYellow": "#e3b341", "brightBlue": "#58a6ff", "brightMagenta": "#bc8cff", "brightCyan": "#56d4dd", "brightWhite": "#ffffff", "background": "#0d1117", "foreground": "#e6edf3", "selection": "#264f78", "cursor": "#58a6ff" }

Hide
Type "source demo/setup.sh"
Enter
Wait+Screen@180s /setup-done/
Type "clear"
Enter
Sleep 500ms
Show

Type "# 1. The nightly backup runs, like every night."
Enter
Sleep 600ms
Type "./nightly-backup.sh"
Enter
Wait+Screen@60s /(?m)^Backup finished: success/
Sleep 1800ms
Enter
Type "# 2. Is it really good? Restore it and check every file on our list."
Enter
Sleep 600ms
Type "backupcheckup drill --manifest app.json --snapshot latest --workdir drills"
Enter
Wait+Screen@60s /RESULT: PASSED/
Sleep 4500ms
Hide
Type "clear"
Enter
Sleep 300ms
Show

Type "# 3. Every file on the list is fine. But does the app start?"
Enter
Sleep 600ms
Type `backupcheckup app-check --manifest app.json --root "$RESTORED" --app profile.json --workdir /tmp`
Enter
Wait+Screen@90s /RESULT: FAILED/
Sleep 7s
Hide
Type "clear"
Enter
Sleep 300ms
Show

Type "# 4. The app needs data/catalog.csv. Nobody had it on the list. Why is it missing?"
Enter
Sleep 600ms
Type "cat nightly-backup.sh"
Enter
Sleep 4500ms
Enter
Type "# The backup skips every .csv file. Fix it, and back up again."
Enter
Sleep 600ms
Type `sed -i "s/ --exclude '\*.csv'//" nightly-backup.sh && ./nightly-backup.sh`
Enter
Wait+Screen@60s /(?m)^Backup finished: success/
Sleep 2500ms
Hide
Type "clear"
Enter
Sleep 300ms
Show

Type "# 5. Check again: restore the files, then start the app."
Enter
Sleep 600ms
Type "backupcheckup drill --manifest app.json --snapshot latest --workdir drills | tail -1"
Enter
Wait+Screen@60s /RESULT: PASSED/
Sleep 1500ms
Type `backupcheckup app-check --manifest app.json --root "$RESTORED" --app profile.json --workdir /tmp --report result.json`
Enter
Wait+Screen@90s /RESULT: PASSED .exit 0. fixture=nightly\s+\$/
Sleep 5s
Hide
Type "clear"
Enter
Sleep 300ms
Show

Type "# 6. Turn the result into a page you can share."
Enter
Sleep 600ms
Type `backupcheckup report result.json -o result.html --title "Customer documents"`
Enter
Wait+Screen@30s /Wrote result.html/
Sleep 2500ms
