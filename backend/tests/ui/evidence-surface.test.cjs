/* Purpose: check the read-only A2UI evidence renderer used during mission replay.
   Behavior: require the task, catalog and supported components before drawing agent text.
   Refs: frontend.md and the A2UI 1.0 specification. Phase: P09/P13. */
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {evidenceLines} = require("../support/student_workspace.js");

test("the A2UI evidence card is scoped to its task and supported catalog", () => {
  const card = {version:"1.0", createSurface:{
    surfaceId:"evidence_xy", catalogId:"https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
    components:[
      {id:"root", component:"Column", children:["line_1","line_0"]},
      {id:"line_0", component:"Text", text:"Computed 26.240 °C"},
      {id:"line_1", component:"Text", text:"Review complete"},
    ],
  }};
  assert.deepEqual(evidenceLines(card,"x-y"),["Review complete","Computed 26.240 °C"]);
  assert.deepEqual(evidenceLines(card,"elsewhere"),[]);
  for(const edit of [
    surface=>{surface.catalogId="unknown";},
    surface=>{surface.components[1].component="Button";},
    surface=>{surface.components[1].text={"@path":"/private"};},
    surface=>{surface.components[0].children[0]="root";},
  ]){
    const changed=structuredClone(card);edit(changed.createSurface);
    assert.deepEqual(evidenceLines(changed,"x-y"),[]);
  }
});
