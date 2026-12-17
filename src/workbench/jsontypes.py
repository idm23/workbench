"""The shape of a decoded JSON document, for code that handles one without a schema.

Tool arguments a model sends, a chat-completions payload, a credential file: each is
JSON whose fields are checked where they are read, so what the type can promise is
only that it is JSON. Narrow with `isinstance` at the point of use.
"""

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
type JsonObject = dict[str, JsonValue]


def json_object(value: JsonValue) -> JsonObject:
    """`value` if it is a JSON object, otherwise an empty one.

    Parameters
    ----------
    value : JsonValue
        The value to read.

    Returns
    -------
    JsonObject
        The object.
    """
    return value if isinstance(value, dict) else {}


def json_list(value: JsonValue) -> list[JsonValue]:
    """`value` if it is a JSON array, otherwise an empty one.

    Parameters
    ----------
    value : JsonValue
        The value to read.

    Returns
    -------
    list[JsonValue]
        The array.
    """
    return value if isinstance(value, list) else []


def json_str(value: JsonValue) -> str:
    """`value` if it is a JSON string, otherwise the empty string.

    Parameters
    ----------
    value : JsonValue
        The value to read.

    Returns
    -------
    str
        The string.
    """
    return value if isinstance(value, str) else ""


def json_number(value: JsonValue) -> float | None:
    """`value` as a number if it is one (a boolean is not), otherwise None.

    Parameters
    ----------
    value : JsonValue
        The value to read.

    Returns
    -------
    float | None
        The number, or `None`.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value
