# F2 project context for the results Critic

This is a maintained project brief, not the conversation transcript or scientific
evidence. It records the current project choices; the saved round configuration
and code-computed evaluation define the actual experiment and numerical policy.

The project explores molecular proposals against F2 (human thrombin). The current
QED-pen campaign optimizes the scalar objective f = F2 + 10*(1−QED) (minimize):
ranking, elites, improvement, and soft_threshold are in f-units, not raw F2.
MW/HA/rot hard filters are off; QED inside f is the druglikeness signal. Prefer
candidates that deepen docking without tanking QED — greasy F2-only wins that raise
f are failures. Predicted pIC50 from the CheMeleon/Chemprop model remains supporting
context. There is no experimentally established lead in this run.

Useful interpretation connects the Designer's stated hypothesis to the observed
computational outputs, identifies conflicting signals, considers how similar the
molecule is to the potency model's training examples, and states what remains
unknown. Designer chemical descriptions and proposed mechanisms may be incorrect.
Curated experimental activities of training neighbors belong to those neighbors,
not to generated candidates. Nearest neighbors can still have low similarity.

The current Critic provides advice for human review. Suggestions do not trigger
new molecule generation, docking, experimental work, or another optimization round.

Maintain this brief when the objective or agreed constraints change. Additional
local paper excerpts or project notes can be explicitly listed in
evaluation.context.documents, with provenance and limitations stated in the text.
