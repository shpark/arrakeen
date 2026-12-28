# open-arrakeen

A Claude Code skill that starts Arrakeen, tells you how to open it, and helps when the page is empty. It keeps the
access token out of transcripts.

Install: run this in the Arrakeen folder. It copies the skill and replaces the placeholder
`/path/to/arrakeen` with the real path. Run it again after moving the folder.

    mkdir -p ~/.claude/skills/open-arrakeen
    sed "s#/path/to/arrakeen#$PWD#" skills/open-arrakeen/SKILL.md > ~/.claude/skills/open-arrakeen/SKILL.md
