"""
Module to get the current user's email and role from Cloud Run IAP headers
with a fallback to DEV_USER_EMAIL environment variable for local development.
"""
import os
import logging
from typing import Optional, Dict, Any

try:
    import streamlit as st
    _streamlit_available = True
except ImportError:
    _streamlit_available = False
    st = None  # type: ignore

logger = logging.getLogger(__name__)


def get_current_user() -> Optional[Dict[str, Any]]:
    """
    Get the current user's info from Cloud Run IAP headers.
    Falls back to the DEV_USER_EMAIL environment variable/secret if the header is not present
    (e.g., during local development).

    Returns:
        A dict with 'email' and 'role' keys, or None if not available.
    """
    email = None

    # Try to get the header from Streamlit request context if available
    if _streamlit_available:
        try:
            # Streamlit provides access to request headers via st.context.headers
            # This works when running in a server context (e.g., Streamlit app)
            if hasattr(st, 'context') and hasattr(st.context, 'headers'):
                headers = st.context.headers
                # The IAP header is 'x-goog-authenticated-user-email'
                user_email = headers.get("x-goog-authenticated-user-email")
                if user_email:
                    # Optionally, you can strip any whitespace
                    user_email = user_email.strip()
                    if user_email.startswith("accounts.google.com:"):
                        user_email = user_email.replace("accounts.google.com:", "")
                    if user_email:
                        logger.debug(
                            f"Retrieved user email from IAP header: {user_email}"
                        )
                        email = user_email
                    else:
                        logger.warning(
                            "IAP header 'x-goog-authenticated-user-email' is empty."
                        )
                else:
                    logger.debug(
                        "IAP header 'x-goog-authenticated-user-email' not found in request headers."
                    )
            else:
                logger.debug(
                    "Streamlit context or headers not available; falling back to secrets/env."
                )
        except Exception as e:
            logger.warning(
                f"Failed to retrieve user email from Streamlit context: {e}. "
                f"Falling back to secrets/env."
            )

    # Fallback to Streamlit secrets (for local development via .streamlit/secrets.toml)
    if not email and _streamlit_available and hasattr(st, 'secrets'):
        try:
            dev_user_email = st.secrets.get("DEV_USER_EMAIL")
        except Exception:
            dev_user_email = None
        if dev_user_email:
            dev_user_email = dev_user_email.strip()
            if dev_user_email:
                logger.debug(
                    f"Retrieved user email from Streamlit secrets: {dev_user_email}"
                )
                email = dev_user_email
            else:
                logger.warning("DEV_USER_EMAIL in Streamlit secrets is set but empty.")

    # Fallback to environment variable
    if not email:
        dev_user_email = os.getenv("DEV_USER_EMAIL")
        if dev_user_email:
            dev_user_email = dev_user_email.strip()
            if dev_user_email:
                logger.debug(
                    f"Retrieved user email from DEV_USER_EMAIL environment variable: {dev_user_email}"
                )
                email = dev_user_email
            else:
                logger.warning("DEV_USER_EMAIL environment variable is set but empty.")
        else:
            logger.debug("DEV_USER_EMAIL environment variable not set.")

    # If we get here, no user email could be determined
    if not email:
        logger.warning(
            "Could not determine current user: no IAP header, no Streamlit secrets, and DEV_USER_EMAIL not set."
        )
        return None

    # Normalize email for consistent DB lookup
    email = email.strip().lower()

    # Fetch (or auto-provision) the user's record and role from the database
    user_id: Optional[int] = None
    role = "user"  # default
    try:
        from database import SessionLocal

        session = SessionLocal()
        try:
            user = get_or_create_user_record(session, email)
            user_id = user.id
            role = user.role
            logger.debug(
                f"Resolved user '{email}' (id={user_id}, role='{role}') from database"
            )
        finally:
            session.close()
    except Exception as e:
        logger.warning(
            f"Failed to fetch/provision user record from database: {e}. Defaulting to role='user'."
        )

    return {"id": user_id, "email": email, "role": role}


def get_or_create_user_record(session, email: str):
    """
    Look up a user by normalized email, auto-provisioning a standard 'user' row
    if they are logging in for the first time (e.g., via Google IAP).
    """
    from sqlalchemy import select
    from models import Users

    clean_email = email.strip().lower()
    stmt = select(Users).where(Users.email == clean_email)
    user = session.execute(stmt).scalar_one_or_none()
    if user is not None:
        return user

    user = Users(email=clean_email, role="user")
    session.add(user)
    session.commit()
    session.refresh(user)
    logger.info(f"Auto-provisioned new user '{clean_email}' (id={user.id}, role='user')")
    return user


def _get_configured_dev_email() -> Optional[str]:
    """Read DEV_USER_EMAIL from Streamlit secrets or environment variables."""
    dev_email = None
    if _streamlit_available and hasattr(st, "secrets"):
        try:
            dev_email = st.secrets.get("DEV_USER_EMAIL")
        except Exception:
            dev_email = None
    if not dev_email:
        dev_email = os.getenv("DEV_USER_EMAIL")
    if dev_email and str(dev_email).strip():
        return str(dev_email).strip().lower()
    return None


def is_local_dev_user(current_user: Optional[Dict[str, Any]]) -> bool:
    """
    Return True ONLY when running locally (never on Cloud Run / IAP) AND
    signed in as the configured local DEV_USER_EMAIL test account.
    """
    if not current_user or not isinstance(current_user, dict):
        return False

    # Never allow in Google Cloud Run containers
    if os.getenv("K_SERVICE"):
        return False

    # Never allow when an IAP authentication header is present
    if _streamlit_available:
        try:
            if hasattr(st, "context") and hasattr(st.context, "headers"):
                iap_header = st.context.headers.get("x-goog-authenticated-user-email")
                if iap_header and str(iap_header).strip():
                    return False
        except Exception:
            pass

    dev_email = _get_configured_dev_email()
    if not dev_email:
        return False

    current_email = (current_user.get("email") or "").strip().lower()
    return bool(current_email) and current_email == dev_email
