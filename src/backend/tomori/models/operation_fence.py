"""存储当前操作纪元和工单操作的代数。

OperationEpoch 以固定主键 1 标识唯一可用的行，其 epoch 列保存当前纪元的 UUID。
TicketOperationFence 以 (epoch, owner_account_id, ticket_id) 为复合主键，
为该纪元内的账号与工单组合保存非负的 generation。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, SmallInteger, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from tomori.db.base import Base


class OperationEpoch(Base):
    __tablename__ = "operation_epoch"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    epoch: Mapped[UUID] = mapped_column(Uuid, nullable=False)


class TicketOperationFence(Base):
    __tablename__ = "ticket_operation_fences"
    __table_args__ = (CheckConstraint("generation >= 0", name="generation"),)

    epoch: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    owner_account_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ticket_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
