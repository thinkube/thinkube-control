# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""
The news and fixes feed: the last feed read from thinkube-fixes, and the news
the user has read.

The status of a fix, and whether a component has a newer version, are not
stored: they are computed from the installed component versions every time
they are read.
"""

from sqlalchemy import Column, DateTime, Integer, JSON, String, Text
from sqlalchemy.sql import func

from app.db.session import Base


class FixFeed(Base):
    """The one row holding the last feed check and the last valid feed."""

    __tablename__ = "fix_feed"

    id = Column(Integer, primary_key=True)
    # The repository the last check fetched.
    url = Column(Text, nullable=True)
    last_checked = Column(DateTime(timezone=True), nullable=True)
    # The failure of the last check, empty when it succeeded.
    last_error = Column(Text, nullable=True)
    # The last feed that passed validation; a failed check leaves it unchanged.
    payload = Column(JSON, nullable=True)
    payload_fetched = Column(DateTime(timezone=True), nullable=True)
    # The commit of thinkube-fixes the payload was read from.
    feed_commit = Column(String(40), nullable=True)
    # Component name -> the VERSION of the component on the platform's branch
    # of thinkube/thinkube, and the file it was read from:
    # {"jupyterhub": {"version": "0.1.3", "path": "ansible/40_thinkube/core/jupyterhub/VERSION"}}
    latest_versions = Column(JSON, nullable=True)
    # The branch and commit of thinkube/thinkube latest_versions was read from.
    versions_branch = Column(Text, nullable=True)
    versions_commit = Column(String(40), nullable=True)
    versions_fetched = Column(DateTime(timezone=True), nullable=True)
    # The failure of the last read of the versions; latest_versions is then from the last read that succeeded.
    versions_error = Column(Text, nullable=True)


class NewsRead(Base):
    """A news entry the user has marked read."""

    __tablename__ = "news_read"

    news_id = Column(String(255), primary_key=True)
    read_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
