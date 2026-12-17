"""Rebuild the vocabulary files shipped in src/ontosvc/align/data from the publishers' RDF.

    python scripts/build_vocab.py [download-dir]

schema.org: https://schema.org/version/latest/schemaorg-current-https.jsonld   (CC BY-SA 3.0)
FIBO:       https://spec.edmcouncil.org/fibo/ontology/master/latest/prod.fibo-quickstart.ttl   (MIT)
            The FIBO file also carries the OMG Commons ontologies FIBO is built on; they are kept, as part of it.
"""
import sys
import urllib.request
from pathlib import Path

from rdflib import Graph, URIRef

from ontosvc.align import vocab as V

SRC = {"schemaorg.jsonld": "https://schema.org/version/latest/schemaorg-current-https.jsonld",
       "fibo.ttl": "https://spec.edmcouncil.org/fibo/ontology/master/latest/prod.fibo-quickstart.ttl"}


def main(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    for name, url in SRC.items():
        if not (tmp / name).exists():
            print("fetching", url)
            urllib.request.urlretrieve(url, tmp / name)

    g = Graph()
    g.parse(tmp / "schemaorg.jsonld", format="json-ld")
    v = V.from_rdf(g, "schema", "schema.org", ["https://schema.org/"], version="latest (fetched 2026-12-17)",
                   license="CC BY-SA 3.0", homepage="https://schema.org",
                   about="The general-purpose vocabulary used across the web for people, organisations, products, events and offers.",
                   prefix="schema")
    # enumeration members are typed with a schema class, not rdfs:Class, so from_rdf has already left them out
    V.dump(v, V.DATA / "schema.json.gz")
    print("schema.org", v.meta())

    g = Graph()
    g.parse(tmp / "fibo.ttl", format="turtle")
    ver = next((str(o) for o in g.objects(URIRef("https://spec.edmcouncil.org/fibo/ontology/master/latest/QuickFIBOProd/"),
                                          URIRef("http://www.w3.org/2002/07/owl#versionIRI"))), "")
    v = V.from_rdf(g, "fibo", "FIBO", ["https://spec.edmcouncil.org/fibo/ontology/", "https://www.omg.org/spec/Commons/"],
                   version="production, " + (ver.rstrip("/").split("/")[-2] if ver else "master/latest, fetched 2026-12-17"),
                   license="MIT", homepage="https://spec.edmcouncil.org/fibo/",
                   about="The Financial Industry Business Ontology of the EDM Council: contracts, parties, accounts, products, "
                         "insurance, loans, securities. Includes the OMG Commons ontologies it builds on.")
    V.dump(v, V.DATA / "fibo.json.gz")
    print("FIBO", v.meta())


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/vocab"))
