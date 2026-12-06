from string import Template


DEFAULT_REMINDER_SUBJECT = "VersaBill reminder: Your plan expires in 3 days"
DEFAULT_REMINDER_BODY = (
    "Hello ${organisation_name} team,\n\n"
    "Your ${plan_name} expires on ${expiry_date}. To avoid an interruption to your workspace, "
    "please sign in to VersaBill and review your renewal options before this date.\n\n"
    "If you have already renewed, thank you. You can disregard this reminder.\n\n"
    "Regards,\nThe VersaBill Team"
)
DEFAULT_WELCOME_SUBJECT = "Welcome to VersaBill, ${organisation_name}"
DEFAULT_WELCOME_BODY = (
    "Hello ${organisation_name} team,\n\n"
    "Welcome to VersaBill. Your workspace is ready, and your Organisation ID is ${organisation_id}.\n\n"
    "To get started, sign in, review your outlet details, and add your first items. "
    "When your catalogue is ready, open POS to create your first bill. "
    "You can invite your team and manage outlet access from the workspace.\n\n"
    "Thank you for choosing VersaBill.\n\n"
    "Regards,\nThe VersaBill Team"
)


def render_email(subject, body, **context):
    rendered_subject = Template(subject).safe_substitute(context)
    return " ".join(rendered_subject.splitlines()).strip(), Template(body).safe_substitute(context)
