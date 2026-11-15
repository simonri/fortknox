from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import TIMESTAMP, Dialect, MetaData, Text, TypeDecorator, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from api.common.utils import generate_uuid, utc_now

my_metadata = MetaData(
  naming_convention={
    "ix": "ix_%(column_0_N_label)s",
    "uq": "%(table_name)s_%(column_0_N_name)s_key",
    "ck": "%(table_name)s_%(constraint_name)s_check",
    "fk": "%(table_name)s_%(column_0_N_name)s_fkey",
    "pk": "%(table_name)s_pkey",
  }
)


class Model(DeclarativeBase):
  __abstract__ = True

  metadata = my_metadata


class IDModel(Model):
  __abstract__ = True

  id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=generate_uuid)


class TimestampedModel(Model):
  __abstract__ = True

  created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, index=True)
  modified_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), onupdate=utc_now, nullable=True, default=None)
  deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True, default=None, index=True)

  def set_modified_at(self) -> None:
    self.modified_at = utc_now()

  def set_deleted_at(self) -> None:
    self.deleted_at = utc_now()


class RecordModel(IDModel, TimestampedModel):
  __abstract__ = True


class CompanyScoped:
  """Marks a model whose rows belong to one company: every model with a `company_id` column (PLAN 4.2).

  The ORM hook adds `with_loader_criteria(CompanyScoped, company_id == ctx.company_id)` to every SELECT, UPDATE
  and DELETE. The mixin declares no column: nullability and the foreign key's ON DELETE differ per table, so
  each model declares its own `company_id`."""


class TextEnum[E: StrEnum](TypeDecorator[E]):
  """A `text` column whose values a CHECK limits to a set, mirrored as a StrEnum. Loads as the enum member."""

  impl = Text
  cache_ok = True

  def __init__(self, enum: type[E]) -> None:
    super().__init__()
    self.enum = enum

  def process_bind_param(self, value: E | str | None, dialect: Dialect) -> str | None:
    return None if value is None else self.enum(value).value

  def process_result_value(self, value: str | None, dialect: Dialect) -> E | None:
    return None if value is None else self.enum(value)


class Vector(UserDefinedType[str]):
  """pgvector's `extensions.vector(n)`. Values pass through in pgvector's text form ('[0.1,0.2,...]')."""

  cache_ok = True

  def __init__(self, dimensions: int) -> None:
    self.dimensions = dimensions

  def get_col_spec(self, **kw: object) -> str:
    return f"extensions.vector({self.dimensions})"
