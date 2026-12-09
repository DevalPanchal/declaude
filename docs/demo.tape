# Terminal recording of a dry run, for the README.
#
#   brew install vhs        # https://github.com/charmbracelet/vhs
#   vhs docs/demo.tape      # writes docs/demo.gif
#
# This runs a REAL dry run against the GitHub account you are logged in to (via `gh`),
# so the recording shows your repository names and commit subjects. Use a demo account
# or check the GIF before publishing it. A dry run never changes anything.

Output docs/demo.gif

Set Shell "bash"
Set FontSize 16
Set Width 1100
Set Height 600
Set Theme "Builtin Dark"
Set TypingSpeed 50ms

Type "uvx declaude --dry-run"
Sleep 500ms
Enter
Sleep 15s
