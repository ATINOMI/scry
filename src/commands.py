from models import Request


def export_argv(request):
    args = [request.action]
    defaults = Request(request.action)
    for key, value in vars(request).items():
        if key in ("action", "expressions") or value == getattr(defaults, key):
            continue
        args.append("--" + key.replace("_", "-"))
        if type(value) is not bool:
            args.append(str(value))
    return args + list(request.expressions)


def powershell(args):
    return "& " + " ".join("'" + a.replace("'", "''") + "'" for a in args)
