"""Mirrors of user facts into the identity provider (Accounted kept them in GoTrue's user_metadata)."""

from api.auth.identity import identity_provider


async def sync_full_name(sub: str, full_name: str) -> None:
  """user_metadata.full_name follows profiles.full_name. The update REPLACES the map, so read-merge-write."""
  provider = identity_provider()
  current = await provider.get_user(sub)
  prior = dict(current.user_metadata) if current else {}
  await provider.update_user(sub, user_metadata={**prior, "full_name": full_name})
