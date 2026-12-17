"""What the unit tests share: the rendered units and their directives."""

SERVICE_NAME = "workbench"


PROJECT_SESSION_NAME = "workbench-project-session"


def directives(unit: str) -> list[str]:
    """The settings a unit actually declares, without the prose.

    These files carry long comments explaining why they are shaped as they are,
    and some of that prose necessarily names the directives it is arguing
    against. An assertion that a directive is absent has to mean absent from
    the configuration, not unmentioned in the reasoning.
    """
    return [
        line.strip()
        for line in unit.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
