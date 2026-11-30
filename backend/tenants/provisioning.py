"""Creating a tenant and its first owner.

One function, two callers: `SignupView` (a stranger provisions themselves) and
`provision_tenant` (an operator provisions a design partner by hand). Both need
the same three things to happen together -- the tenant, the account, the
membership -- and needed to happen together identically, or a bug fixed in one
path would still be live in the other.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.utils.text import slugify

from accounts.models import Membership, Role, User
from tenants.models import Tenant


class SlugTaken(Exception):
    """The caller asked for a specific slug and it is already in use.

    Raised only when a slug was explicitly requested (the CLI); signup never
    sees this, because `unique_slug` always finds a free one instead of
    failing on a collision the person signing up cannot see or fix.
    """


class EmailAlreadyRegistered(Exception):
    """A signup tried to provision an email that already has an account.

    Only raised for `Membership.Source.SIGNUP`. The CLI's `--attach` path
    means the same "email already exists" fact deliberately takes the other
    branch -- an operator who typed that email already trusts it belongs to
    the person they mean to add a tenant for. A stranger on the internet gets
    no such benefit of the doubt.
    """


@dataclass(frozen=True)
class Provisioned:
    tenant: Tenant
    user: User
    membership: Membership
    user_created: bool


def unique_slug(seed: str) -> str:
    """The first available slug derived from `seed`, appending -2, -3, ... as needed."""
    base = slugify(seed) or "org"
    slug = base
    suffix = 2
    while Tenant.objects.filter(slug=slug).exists():
        slug = f"{base}-{suffix}"
        suffix += 1
    return slug


def slug_for(slug: str) -> str:
    """A caller-chosen slug, or raise if it is already taken."""
    candidate = slugify(slug)
    if not candidate:
        raise ValueError("slug must contain at least one letter or digit")
    if Tenant.objects.filter(slug=candidate).exists():
        raise SlugTaken(candidate)
    return candidate


@transaction.atomic
def provision(
    *,
    slug: str,
    name: str,
    shape: str,
    owner_email: str,
    owner_password: str | None = None,
    membership_source: str = Membership.Source.SIGNUP,
) -> Provisioned:
    """Create a tenant and its owner, or attach a new tenant to an existing user.

    `owner_password` is ignored when the user already exists -- provisioning a
    second organisation for someone must never touch the password on their
    first one. The DataPolicy row is created by the post_save signal on
    Tenant, which reads `shape` itself; this function does not duplicate that
    decision.

    Raises `EmailAlreadyRegistered` for `Membership.Source.SIGNUP` when the
    email is already in use, instead of taking the attach branch. This check
    has to live here, inside the same atomic block as the create, not only in
    the view that calls it: a check made before calling `provision()` leaves a
    window between "no such user" and "create one" that two concurrent
    signups for the same address can both pass, with the second one silently
    attaching a new, unwanted tenant to whichever account the first one just
    created -- no password proven, no session gained by the second caller, but
    a spurious OWNER membership left on someone else's account. Checking again
    right here closes the common case; the `IntegrityError` catch below closes
    the residual race where both requests' SELECTs land before either commits.
    """
    user = User.objects.filter(email__iexact=owner_email).first()
    if user is not None and membership_source == Membership.Source.SIGNUP:
        raise EmailAlreadyRegistered(owner_email)

    tenant = Tenant.objects.create(slug=slug, name=name, shape=shape)

    created = user is None
    if created:
        try:
            with transaction.atomic():
                user = User.objects.create_user(email=owner_email, password=owner_password)
        except IntegrityError as exc:
            if membership_source == Membership.Source.SIGNUP:
                raise EmailAlreadyRegistered(owner_email) from exc
            # The CLI's --attach path re-reads rather than re-raising: the
            # race is between two operators, not an operator and a stranger,
            # and the second one's intent ("attach to this email") is still
            # satisfiable once the winner's row is visible.
            user = User.objects.get(email__iexact=owner_email)
            created = False

    membership = Membership.objects.create(
        user=user, tenant=tenant, role=Role.OWNER, source=membership_source
    )
    return Provisioned(tenant=tenant, user=user, membership=membership, user_created=created)
