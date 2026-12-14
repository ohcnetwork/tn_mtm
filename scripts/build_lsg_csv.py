"""Convert the Care TN LGD audit files to a parent-first, ID-keyed snapshot."""

import argparse
import csv
import json
from pathlib import Path

ROOT = "lgd:state:33"
BODY_KINDS = {
    "Block Panchayat": "block_panchayat",
    "Town Panchayat": "town_panchayat",
    "Corporation": "corporation",
    "Municipality": "municipality",
}


def build(source, output):
    nodes = {}

    def add(key, parent, name, kind, number="", **metadata):
        row = (
            key,
            parent,
            name,
            kind,
            number,
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
        )
        if nodes.setdefault(key, row) != row:
            raise ValueError(f"Conflicting rows for {key}")
        return key

    add(ROOT, "", "LSGD", "state", lgd_code="33", state="Tamil Nadu")
    for path in (
        source / "audit" / "ward_crosswalk.csv",
        source / "parents_without_wards.csv",
    ):
        with path.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file, strict=True):
                if row["State"] != "Tamil Nadu":
                    raise ValueError(f"Unexpected state in {path}")
                district = row["LGD District"]
                body = row["LGD Union or ULB"]
                kind = BODY_KINDS[row["Local Body Type"]]
                parent = add(
                    f"lgd:district:{district}",
                    ROOT,
                    row["District"],
                    "district",
                    lgd_code=district,
                )
                parent = add(
                    f"lgd:body:{body}",
                    parent,
                    f"{row['Local Body']} {row['Local Body Type']}",
                    kind,
                    lgd_code=body,
                )
                if gp := row["LGD Gram Panchayat"]:
                    parent = add(
                        f"lgd:body:{gp}",
                        parent,
                        f"{row['Grama Panchayat']} Grama Panchayat",
                        "grama_panchayat",
                        lgd_code=gp,
                    )
                if "Reason" in row:
                    continue
                codes = row["LGD Ward Code(s)"].split(" / ")
                number = row["Ward Number"]
                add(
                    f"lgd:ward:{codes[0]}",
                    parent,
                    f"{number}: {row['Ward Name']}",
                    "ward",
                    number,
                    lgd_ward_codes=codes,
                    original_name=row["Original Ward Name"],
                )

    with output.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(
            ["key", "parent_key", "name", "kind", "ward_number", "source_metadata"]
        )
        writer.writerows(nodes.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="The data/tn_lsg directory in Care.")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.source, args.output)
