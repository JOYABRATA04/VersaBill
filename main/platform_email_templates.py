from string import Template


DEFAULT_ACTIVATION_SUBJECT = "Your Minty ${plan_name} plan is active"
DEFAULT_ACTIVATION_BODY = (
    "Hello ${organisation_name} team,\n\n"
    "Thank you for choosing Minty. Your ${plan_name} plan is now active across your organisation. "
    "Your team can sign in with their existing accounts.\n\n"
    "You can review usage and remaining limits in Organisation settings. "
    "If any details below look incorrect, please contact Minty Administration.\n\n"
    "Happy billing,\nThe Minty Team"
)


DEFAULT_REMINDER_SUBJECT = "Minty reminder: Your ${plan_name} ${expiry_timeframe}"
DEFAULT_REMINDER_BODY = (
    "Hello ${organisation_name} team,\n\n"
    "Your ${plan_name} ${expiry_timeframe} (${expiry_date}). To avoid any interruption to your workspace, "
    "please sign in to Minty and review your renewal options before expiration.\n\n"
    "If you have already renewed, thank you. You can disregard this reminder.\n\n"
    "Regards,\nThe Minty Team"
)
DEFAULT_EXPIRED_SUBJECT = "Your Minty ${plan_name} has expired"
DEFAULT_EXPIRED_BODY = (
    "Hello ${organisation_name} team,\n\n"
    "Your ${plan_name} expired on ${expiry_date}. Access to your Minty workspace has been paused, "
    "and your business data remains safely preserved.\n\n"
    "To restore uninterrupted billing, reporting, and team access, please sign in to Minty or contact "
    "our team to renew or upgrade your plan.\n\n"
    "If you have already completed a renewal, please disregard this message or reach out to us "
    "for assistance.\n\n"
    "Regards,\nThe Minty Team"
)
DEFAULT_WELCOME_SUBJECT = "Welcome to Minty, ${organisation_name}"
DEFAULT_WELCOME_BODY = (
    "Hello ${organisation_name} team,\n\n"
    "Welcome to Minty. Your workspace is ready, and your Organisation ID is ${organisation_id}.\n\n"
    "To get started, sign in, review your outlet details, and add your first items. "
    "When your catalogue is ready, open POS to create your first bill. "
    "You can invite your team and manage outlet access from the workspace.\n\n"
    "Thank you for choosing Minty.\n\n"
    "Regards,\nThe Minty Team"
)


DEFAULT_MEMBER_WELCOME_SUBJECT = "Welcome to ${organisation_name} on Minty"
DEFAULT_MEMBER_WELCOME_BODY = (
    "Hi ${member_name},\n\n"
    "The ${organisation_name} team has invited you to its Minty workspace. "
    "Your access is set up for the ${role_name} role. Follow the steps below to get started.\n\n"
    "If you don’t recognise this invitation, you can ignore this email.\n\n"
    "See you at the counter,\nThe Minty Team"
)


DEFAULT_HOT_LEAD_SUBJECT = "We received your Minty enquiry"
DEFAULT_HOT_LEAD_BODY = (
    "Thanks for getting in touch with Minty. Our team will review your enquiry "
    "and follow up by email.\n\n"
    "Keep this reference handy if you contact us about the same enquiry.\n\n"
    "Regards,\nThe Minty Team"
)


def render_email(subject, body, **context):
    rendered_subject = Template(subject).safe_substitute(context)
    return " ".join(rendered_subject.splitlines()).strip(), Template(body).safe_substitute(context)
