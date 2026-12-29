"""Site templates. A template is the capability source of a site.

Known templates are every template a site may have. Offered templates are the ones a Subscriber
may choose when creating a site; the others are set up by an operator."""
SANTE = "sante"
FRATERNITY = "fraternity"
TEMPLATES = {SANTE: "Santé", FRATERNITY: "Fraternity"}
CHOICES = list(TEMPLATES.items())
OFFERED = (SANTE,)


def offered():
    """The templates a subscriber may choose when creating a site."""
    return [{"id": key, "label": TEMPLATES[key]} for key in OFFERED]
