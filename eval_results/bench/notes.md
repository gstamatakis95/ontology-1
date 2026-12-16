**Where the service stands against published systems**

- **Conversations to a schema and its values (Schema-Guided Dialogue).** On three services it had never seen and with no schema given, the service induced about two thirds of the gold slots (slot F1 0.68) and filled them with value precision 0.94 and recall 0.73 (value F1 0.81). Published induction systems report a higher slot F1 (0.77 to 0.85) under a looser matching protocol and a far lower value F1 (0.46 to 0.49). This is the benchmark closest to the product's job.
- **Ontology-driven extraction (Text2KGBench).** F1 0.42 on all 735 sampled sentences of the 19 ontologies against 0.30 for the published baseline, with no hallucinated subject, relation or object (the baselines hallucinate 7 to 28%).
- **Relations in dialogue (DialogRE).** With the argument pairs given, F1 0.66 on the full test set. That sits inside the range of published zero-shot GPT-3.5 prompts (0.59 to 0.75) and below supervised models (0.77 to 0.79). With no pairs given, the realistic setting, F1 is 0.53 with precision 0.87 and recall 0.38.
- **Relations in documents (Re-DocRED).** F1 0.27 with entities given against 0.19 for the best published zero-shot system and 0.80 for supervised models.
- **Taxonomy (LLMs4OL Task C).** F1 0.59 on MatOnto, a little under the challenge winner's 0.66 on a different half of the data; 0.95 on schema.org, which the models have certainly read.

**The pattern: high precision, low recall, on purpose**

The service only stores a fact it can quote. On every extraction benchmark precision is well above recall, and the audit shows that the measured precision is itself an underestimate on documents: 19 of 20 Re-DocRED predictions that the benchmark counted as wrong are supported by the text (the gold annotation does not contain them), and 19 of 20 predictions are entailed by the cited evidence alone. On DialogRE, 14 of 30 such "errors" are supported by the dialogue.

Dev and test agree within a few points on DialogRE, Re-DocRED and LLMs4OL, so the tuning did not overfit the dev samples. Text2KGBench drops from 0.48 (95 dev sentences) to 0.42 (735 test sentences) and Schema-Guided Dialogue from 0.72 to 0.68 on different services; both are within what those small dev samples can show.

**What is weak**

- **Recall on implied facts.** Re-DocRED recall is 0.18. The gold includes everything inferable (a village in a district is also in the province and the country); the service reports what is stated. A reasoning step over the committed graph (transitive part-of, inverse relations) would recover part of this and is not built.
- **Over-assertion when pairs are supplied.** Asked pair by pair on DialogRE, the extractor reads terms of address as titles ("honey", "dude": 131 predicted `per:title` against 78 gold, F1 0.44) and attributes a line to the wrong listener. Only 18 of 30 sampled DialogRE predictions are entailed by their cited evidence alone, mostly because the quote does not establish which speaker is being addressed. Without supplied pairs, precision is 0.87.
- **Slots that are never spoken as a value.** On Schema-Guided Dialogue the missed gold slots are yes/no and count slots (`has_garage`, `smoking_allowed`, `number_of_beds`), and the wrongly induced ones are bookkeeping (`status` of a booking, a `search` class).
- **Specialist taxonomies.** MatOnto (materials science) is at 0.59 with 64% agreement between the three samples (97% on schema.org, which scores 0.95).
- **Stability of the induced schema across seeds** is still under its gate; see the section on the two known weaknesses.

**What cannot be concluded**

These are not customer support or insurance calls, several samples are a few hundred items, each benchmark ran once, and the public data may be in the models' training sets. The comparison shows that the algorithm is competitive with published zero-shot systems on neutral ground and where its losses are; it does not predict a number on the project's own data.
