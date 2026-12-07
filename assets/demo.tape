# Reproducible Charmbracelet VHS recording script for reel-notes.
# Run `vhs assets/demo.tape` from the repository root to render assets/demo.gif.

Output assets/demo.gif

Set Shell "bash"
Set FontSize 13
Set Width 960
Set Height 560
Set Padding 20
Set Theme "Catppuccin Mocha"
Set TypingSpeed 35ms

Hide
Type "export PS1='$ '"
Enter
Type "clear"
Enter
Show

Type "python3 plugins/media-downloader/scripts/download.py --help"
Enter
Sleep 2s

Type "python3 plugins/sumtube/scripts/summarize.py --help"
Enter
Sleep 3s