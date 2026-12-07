# Reproducible Charmbracelet VHS recording script for reel-notes.
# Run `vhs assets/demo.tape` from the repository root to render assets/demo.gif.

Output assets/demo.gif

Set Shell "zsh"
Set FontSize 14
Set Width 960
Set Height 540
Set Padding 20
Set Theme "Catppuccin Mocha"
Set TypingSpeed 40ms

Type "python3 plugins/media-downloader/scripts/setup.py --check"
Enter
Sleep 1.5s

Type "python3 plugins/sumtube/scripts/setup.py --check"
Enter
Sleep 1.5s

Type "python3 plugins/sumtube/scripts/summarize.py --help"
Enter
Sleep 3s