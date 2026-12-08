"""Stubs of agent.api.16's rollouts the dashboard layout reads (needed by web_shell.delta.01). PLAN 4.10."""

from api.common.port_stub import PortStub


def is_support_assistant_enabled(company_id: str | None) -> bool:
  """src/lib/agent/support/rollout.ts isSupportAssistantEnabled: the AI assistant in the support dialog."""
  raise PortStub("src/lib/agent/support/rollout.ts:isSupportAssistantEnabled")


def should_offer_discord_invite(*, dismissed_at: str | None, is_sandbox: bool, is_anonymous: bool, on_brand_host: bool, self_hosted: bool) -> bool:
  """src/lib/community/discord-invite.ts shouldOfferDiscordInvite: the one-time Discord card above the user menu."""
  raise PortStub("src/lib/community/discord-invite.ts:shouldOfferDiscordInvite")
