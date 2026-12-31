"""TIC Identity API types for BankID (port of src/extensions/general/tic/lib/bankid-types.ts). API reference: https://id.tic.io/api/v1.

The keys are the wire's."""

from typing import Literal, NotRequired, TypedDict


class BankIdStartRequest(TypedDict):
  endUserIp: str
  userAgent: NotRequired[str]
  personalNumber: NotRequired[str]
  callbackUrl: NotRequired[str]
  webhookUrl: NotRequired[str]
  state: NotRequired[str]


class BankIdStartResponse(TypedDict):
  sessionId: str
  provider: str
  orderRef: str
  autoStartToken: str
  qrStartToken: str
  qrStartSecret: str
  subscriptionToken: str
  sessionExpiresAt: str
  endUserIp: str


class BankIdUser(TypedDict):
  personalNumber: str
  givenName: str
  surname: str
  name: str


class BankIdSignRequest(TypedDict):
  """POST /auth/bankid/sign. The signer approves userVisibleData in the BankID app and the signature binds it; userNonVisibleData rides in
  the signature unseen (TIC's advice: put the document hash there)."""

  endUserIp: str
  userAgent: NotRequired[str]
  # Shown in the BankID app. Max 40 000 characters.
  userVisibleData: str
  userVisibleDataFormat: NotRequired[Literal["simpleMarkdownV1"]]
  # Signed but not shown. Max 200 000 characters.
  userNonVisibleData: NotRequired[str]
  # 12 digits; only this person can sign the order.
  personalNumber: NotRequired[str]


class BankIdSignatureData(TypedDict):
  """The signature a completed sign session collects."""

  # XML-DSig, base64: the signed texts, the signer's certificate and the signature.
  value: str
  # OCSP response, base64: the certificate was valid when the signer signed.
  ocspResponse: str


# `collected`: TIC has already handed the completed result out (it does so at most twice per session, poll and collect combined) and will
# not again; `user` is absent. Seen 2026-09-10 (#2471), not in TIC's documentation. /poll answers `failed` for it unless the flow cookie
# holds the sealed result.
type BankIdSessionStatus = Literal["pending", "complete", "failed", "cancelled", "collected"]


class BankIdCollectResponse(TypedDict):
  sessionId: str
  # An expired session's 410 body has none.
  status: NotRequired[BankIdSessionStatus]
  hintCode: NotRequired[str]
  user: NotRequired[BankIdUser]
  completedAt: NotRequired[str]
  orderCount: NotRequired[int]
  maxOrders: NotRequired[int]
  sessionExpiresInSeconds: NotRequired[int]
  # Present for a completed sign session.
  signature: NotRequired[BankIdSignatureData]


class BankIdPollResponse(BankIdCollectResponse):
  message: NotRequired[str]
  messageEn: NotRequired[str]
  # Updated tokens on order regeneration (about every 25 s).
  qrStartToken: NotRequired[str]
  qrStartSecret: NotRequired[str]
  # Present when status is 'failed'.
  error: NotRequired[str]


type EnrichmentType = Literal["SPAR", "CompanyRoles", "PropertyOwnership", "Income", "IpIntelligence", "Full"]


class EnrichmentRequest(TypedDict):
  sessionId: str
  types: list[EnrichmentType]
  webhookUrl: NotRequired[str]
  state: NotRequired[str]


class EnrichmentResponse(TypedDict):
  enrichmentId: str
  sessionId: str
  # Pending, Processing, Completed, PartiallyCompleted or Failed; TIC has been seen answering in lower case.
  status: str
  requestedTypes: list[EnrichmentType]
  completedTypes: list[EnrichmentType]
  secureUrl: str
  secureUrlExpiresAtUtc: str
  # A refused enrichment answers HTTP 200 with the reason here.
  error: NotRequired[str]


class SparData(TypedDict):
  Person_IdNummer: str
  Person_PersonIdTyp: str
  Skydd_Sekretessmarkering: bool
  Skydd_SkyddadFolkbokforing: bool
  Namn_Fornamn: str
  Namn_Mellannamn: NotRequired[str]
  Namn_Efternamn: str
  Namn_Tilltalsnamn: NotRequired[str]
  PersonDetaljer_Kon: str
  PersonDetaljer_Fodelsedatum: str
  Folkbokforing_FolkbokfordLanKod: NotRequired[str]
  Folkbokforing_FolkbokfordKommunKod: NotRequired[str]
  Folkbokforingsadress_SvenskAdress_CareOf: NotRequired[str]
  Folkbokforingsadress_SvenskAdress_Utdelningsadress1: NotRequired[str]
  Folkbokforingsadress_SvenskAdress_Utdelningsadress2: NotRequired[str]
  Folkbokforingsadress_SvenskAdress_PostNr: NotRequired[str]
  Folkbokforingsadress_SvenskAdress_Postort: NotRequired[str]


class CompanyRole(TypedDict):
  companyId: int
  companyRegistrationNumber: str
  legalName: str
  legalEntityType: str
  positionTypes: list[str]
  positionDescriptions: list[str]
  positionStart: str
  positionEnd: str | None
  companyStatus: str
  signatureDescription: NotRequired[str]


class EnrichmentData(TypedDict):
  personalNumber: str
  name: str
  enrichedAtUtc: NotRequired[str]
  spar: NotRequired[SparData]
  companyRoles: NotRequired[list[CompanyRole]]
