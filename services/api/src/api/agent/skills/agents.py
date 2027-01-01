"""src/lib/agent-skills/agents.ts: the agents every company has. Only COMMUNITY_OPEN is ported; agent.api.02 ports the rest."""

# Community sharing (share, upvote, community items and authors): the page, the knowledge picker and the share route all read
# this one switch. Shared items are reviewed and published through the public MIT repo erp-mafia/accounted-skills. Withdrawing
# returns an item to private and hides a published text from every AI at once.
COMMUNITY_OPEN = True
