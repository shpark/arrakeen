# post-notice

A Claude Code skill that tells agents when and how to leave a notice for you in Arrakeen.

Install: run this in the Arrakeen folder. It copies the skill and replaces the placeholder
`/path/to/arrakeen` with the real path. Run it again after moving the folder.

    mkdir -p ~/.claude/skills/post-notice
    sed "s#/path/to/arrakeen#$PWD#" skills/post-notice/SKILL.md > ~/.claude/skills/post-notice/SKILL.md
