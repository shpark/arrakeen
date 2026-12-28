# arrakeen-notify

A Claude Code skill that tells agents when and how to leave a notice for you in Arrakeen.

Install: run this in the Arrakeen folder. It copies the skill and replaces the placeholder
`/path/to/arrakeen` with the real path. Run it again after moving the folder.

    mkdir -p ~/.claude/skills/arrakeen-notify
    sed "s#/path/to/arrakeen#$PWD#" skills/arrakeen-notify/SKILL.md > ~/.claude/skills/arrakeen-notify/SKILL.md
