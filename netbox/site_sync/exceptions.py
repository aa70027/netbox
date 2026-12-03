from django.core.exceptions import ValidationError


class MissingDependency(ValidationError):
    """The referenced record must arrive before synchronization can finish."""
