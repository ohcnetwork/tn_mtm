"""The PDS smart card number as a Care instance patient identifier.

The bulk import records each family's smart card number on every member. Imports
find the configuration by its system URI, so each instance can create its own
copy with ``manage.py create_tn_patient_identifiers``.
"""

from care.emr.models.patient import (
    Patient,
    PatientIdentifier,
    PatientIdentifierConfig,
)
from care.emr.resources.patient_identifier.spec import (
    IdentifierConfig,
    PatientIdentifierRetrieveConfig,
    PatientIdentifierStatus,
    PatientIdentifierUse,
)

SMART_CARD_SYSTEM = "urn:care_tn:pds:smart-card"


def smart_card_definition():
    return IdentifierConfig(
        use=PatientIdentifierUse.secondary,
        description=(
            "Tamil Nadu PDS smart card (family ration card) number. "
            "Every member of the family shares it. Maintained by PDS imports."
        ),
        system=SMART_CARD_SYSTEM,
        required=False,
        unique=False,
        regex=r"^[0-9]{12}$",
        display="Smart card (PDS)",
        # Imports keep it current, so Care does not let users edit it.
        auto_maintained=True,
        retrieve_config=PatientIdentifierRetrieveConfig(),
    ).model_dump(mode="json")


def smart_card_configs():
    return PatientIdentifierConfig.objects.filter(
        facility__isnull=True, config__system=SMART_CARD_SYSTEM
    )


def smart_card_config():
    """The active instance configuration, or None when it is missing or ambiguous."""
    configs = list(
        smart_card_configs().filter(status=PatientIdentifierStatus.active.value)[:2]
    )
    return configs[0] if len(configs) == 1 else None


def ensure_smart_card_config():
    """Create the configuration if needed. Returns (config, created)."""
    existing = list(smart_card_configs()[:2])
    if len(existing) > 1:
        msg = "More than one smart card identifier configuration exists."
        raise ValueError(msg)
    if existing:
        config = existing[0]
        if config.status != PatientIdentifierStatus.active.value:
            msg = f"The smart card identifier configuration is {config.status}."
            raise ValueError(msg)
        return config, False
    config = PatientIdentifierConfig.objects.create(
        status=PatientIdentifierStatus.active.value, config=smart_card_definition()
    )
    return config, True


def set_smart_card(patient_ids, card_number, config, user):
    """Record the card number on each patient. Returns how many changed."""
    changed = 0
    for patient in Patient.objects.filter(pk__in=patient_ids):
        identifier = PatientIdentifier.objects.filter(
            patient=patient, config=config, facility__isnull=True
        ).first()
        if identifier is None:
            PatientIdentifier.objects.create(
                patient=patient,
                config=config,
                value=card_number,
                created_by=user,
                updated_by=user,
            )
        elif identifier.value != card_number:
            identifier.value = card_number
            identifier.updated_by = user
            identifier.save(update_fields=["value", "updated_by", "modified_date"])
        else:
            continue
        patient.build_instance_identifiers()
        patient.save(update_fields=["instance_identifiers"])
        changed += 1
    return changed
