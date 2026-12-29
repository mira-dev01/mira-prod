from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.database import get_db
from app.integrations import cloudinary_client
from app.models.user import User
from app.schemas.user import CallHoursStatus, HostOnboarding, HostOnboardingResponse, UserOut, UserUpdate
from app.services import call_ownership, faq_service
from app.utils.rate_limit import transcribe_rate_limit

router = APIRouter(prefix="/auth", tags=["auth"])

_MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10MB -- matches properties.py's own photo upload cap
_ALLOWED_PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}


@router.post("/register-host/transcribe-intro")
async def transcribe_registration_intro(
    audio: UploadFile = File(...),
    current_user: User = Depends(transcribe_rate_limit),
) -> dict:
    """Transcribes a prospective host's recorded voice agent intro (the
    "Add your voice agent's intro" onboarding step) to text.

    Requires a Clerk session: the only caller is the dashboard onboarding
    page, which runs after sign-up (get_current_user creates the local User
    row on first sight, so a brand-new host is already authenticated here).
    It used to be open to the internet, which let anyone run up the Sarvam
    bill; now it is authenticated, size-capped and rate-limited per user
    (see faq_service.transcribe_gap_answer_audio and utils/rate_limit.py).
    """
    text = await faq_service.transcribe_gap_answer_audio(audio)
    if not text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Could not transcribe audio -- please try again or type it instead")
    return {"text": text}


@router.post("/onboarding", response_model=HostOnboardingResponse, status_code=status.HTTP_200_OK)
async def onboard_host(
    payload: HostOnboarding,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> HostOnboardingResponse:
    """Fills in the business fields Clerk's own sign-up form doesn't collect,
    called from the post-signup onboarding page once get_current_user has
    already resolved a real (Clerk-authenticated) User row.

    No property is collected or imported here. A host can have one property
    or a hundred, on Airbnb or on their own website, so the wizard doesn't
    ask for a listing; properties come from Properties (import or add by
    hand) and, later, from a CRM sync.
    """
    if payload.business_phone != current_user.lead_exophone:
        existing_exophone = await db.scalar(select(User).where(User.lead_exophone == payload.business_phone))
        if existing_exophone is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "That Agent Call Intake Number is already registered")

    current_user.name = payload.name
    current_user.phone = payload.phone
    current_user.business_name = payload.business_name
    current_user.lead_exophone = payload.business_phone
    current_user.airbnb_host_status = payload.airbnb_host_status
    current_user.property_count_estimate = payload.property_count_estimate
    current_user.agent_first_message = payload.agent_first_message
    current_user.interests = payload.interests
    await db.commit()

    return HostOnboardingResponse()


@router.get("/me", response_model=UserOut)
async def me(current_user: User = Depends(get_current_user)) -> User:
    return current_user


async def _upload_host_image(file: UploadFile, current_user: User, db: AsyncSession) -> str:
    """Shared by /me/photo and /me/banner -- same Cloudinary upload pattern
    as POST /properties/{id}/photos, just replacing a single *_url field
    instead of appending to an array."""
    if file.content_type not in _ALLOWED_PHOTO_TYPES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "File must be an image (jpeg, png, webp, or heic)")

    data = await file.read()
    if len(data) > _MAX_PHOTO_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Image must be under 10MB")

    try:
        return await cloudinary_client.upload_image_bytes(data, folder=f"mira/hosts/{current_user.id}")
    except Exception as exc:  # noqa: BLE001 - surface as a clean 502 rather than a raw SDK/connection error
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Photo upload failed: {exc}") from exc


@router.post("/me/photo", response_model=UserOut)
async def upload_my_photo(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    current_user.photo_url = await _upload_host_image(file, current_user, db)
    await db.commit()
    await db.refresh(current_user)
    return current_user


@router.post("/me/banner", response_model=UserOut)
async def upload_my_banner(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    current_user.banner_url = await _upload_host_image(file, current_user, db)
    await db.commit()
    await db.refresh(current_user)
    return current_user


@router.patch("/me", response_model=UserOut)
async def update_me(
    payload: UserUpdate, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> User:
    if payload.lead_exophone is not None and payload.lead_exophone != current_user.lead_exophone:
        existing = await db.scalar(select(User).where(User.lead_exophone == payload.lead_exophone))
        if existing is not None and existing.id != current_user.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "That Agent Call Intake Number is already in use")

    if payload.twilio_lead_number is not None and payload.twilio_lead_number != current_user.twilio_lead_number:
        existing_twilio = await db.scalar(
            select(User).where(User.twilio_lead_number == payload.twilio_lead_number)
        )
        if existing_twilio is not None and existing_twilio.id != current_user.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "That Twilio lead number is already in use")

    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(current_user, field, value)

    await db.commit()
    await db.refresh(current_user)
    return current_user


@router.get("/me/call-hours-status", response_model=CallHoursStatus)
async def get_my_call_hours_status(current_user: User = Depends(get_current_user)) -> CallHoursStatus:
    """The account's live routing decision right now -- same resolver call
    (resolve_effective_call_owner) the Exotel call-routing webhook makes on
    a real inbound call, so this can never drift from what actually happens
    on the next call. Lets the Settings page show real-time confirmation
    ("calls are going to your phone right now" / "Mira is answering right
    now") instead of just echoing the saved config, which alone can't tell
    a host whether they're inside or outside their own window at this
    moment, or whether a save has actually taken effect.

    No property in scope (this is account-global) -- resolve_effective_call_
    owner's property_ argument is accepted but never read either way, see
    its own docstring.
    """
    now = datetime.now(timezone.utc)
    try:
        owner = call_ownership.resolve_effective_call_owner(None, current_user, now)
    except call_ownership.InvalidCallOwnershipConfigError:
        # Malformed stored config (shouldn't happen -- UserUpdate's own
        # validators reject this at write time) -- report MIRA/disabled
        # rather than raising, matching the webhook's own fail-closed-to-
        # MIRA policy for this exact error (app/api/v1/webhooks/exotel.py).
        return CallHoursStatus(enabled=False, current_owner="MIRA", checked_at=now)

    return CallHoursStatus(enabled=current_user.host_call_hours_enabled, current_owner=owner.value, checked_at=now)
