"""Owner-defined intervals in local calendar time."""
from datetime import datetime, timezone

from .offload_host import downtime_intervals, scheduled_downtime


def arguments(commands, *, farm=False):
    parser = commands.add_parser("downtime", help="list, add or remove scheduled downtime")
    if farm:
        parser.add_argument("--remote", action="store_true",
                            help="manage the named Mac's own here schedule over SSH")
    parser.add_argument("target")
    parser.add_argument("change", choices=("list", "add", "remove"), nargs="?", default="list")
    parser.add_argument("name", nargs="?", help="unique rule name on this resource")
    parser.add_argument("--zone", help="IANA time zone")
    parser.add_argument("--start", help="YYYY-MM-DDTHH:MM once, or HH:MM with --days")
    parser.add_argument("--end", help="exclusive end in the same format, equal times mean a full day")
    parser.add_argument("--days", help="weekly start days, such as mon,tue,wed,thu,fri")
    parser.add_argument("--reason")


def receiver_arguments(args):
    """Forward only schedule arguments to the receiving Mac's local command."""
    words = ["farm", "downtime", "here", args.change]
    if args.name is not None:
        words.append(args.name)
    for option in ("zone", "start", "end", "days", "reason"):
        value = getattr(args, option)
        if value is not None:
            words.append(f"--{option}={value}")
    return words


def edit(resource, args):
    rules = resource.setdefault("downtime", {})
    if args.change != "add" and any((args.zone, args.start, args.end, args.days, args.reason)):
        raise ValueError("only add takes schedule options")
    if args.change == "list":
        if args.name:
            raise ValueError("list takes only the target")
    elif not args.name:
        raise ValueError("give the rule a name")
    elif args.change == "remove":
        if args.name not in rules:
            raise ValueError(f"unknown rule {args.name}")
        del rules[args.name]
    else:
        if args.name in rules:
            raise ValueError(f"rule {args.name} already exists")
        if not (args.zone and args.start and args.end):
            raise ValueError("add requires --zone, --start and --end")
        rule = dict(zone=args.zone, start=args.start, end=args.end, reason=args.reason,
                    days=args.days.lower().split(",") if args.days is not None else [])
        list(downtime_intervals(rule, datetime.now(timezone.utc)))
        rules[args.name] = rule
    print(args.target, scheduled_downtime(rules) or "outside scheduled downtime")
    for name, rule in rules.items():
        print(name, ",".join(rule["days"]), rule["start"], rule["end"], rule["zone"], rule["reason"] or "")
    if not rules:
        resource.pop("downtime", None)
