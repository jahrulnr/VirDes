package mcpserver

import (
	"encoding/json"
	"strings"
	"testing"
)

func normalizedArgs(t *testing.T, raw string) map[string]json.RawMessage {
	t.Helper()
	var args map[string]json.RawMessage
	if err := json.Unmarshal(normalizeComputerArguments(json.RawMessage(raw)), &args); err != nil {
		t.Fatalf("normalized arguments for %s are invalid JSON: %v", raw, err)
	}
	return args
}

func TestNormalizeComputerArgumentsPassesPlainArrayThrough(t *testing.T) {
	args := normalizedArgs(t, `{"action":"left_click","coordinate":[668,852]}`)
	if string(args["coordinate"]) != `[668,852]` {
		t.Fatalf("coordinate = %s", args["coordinate"])
	}
}

func TestNormalizeComputerArgumentsUnwrapsItemObject(t *testing.T) {
	args := normalizedArgs(t, `{"action":"left_click","coordinate":{"item":[525,649]}}`)
	if string(args["coordinate"]) != `[525,649]` {
		t.Fatalf("coordinate = %s", args["coordinate"])
	}
}

func TestNormalizeComputerArgumentsUnwrapsNestedItemObjects(t *testing.T) {
	args := normalizedArgs(t, `{"action":"left_click","coordinate":{"item":{"item":[668,852]}}}`)
	if string(args["coordinate"]) != `[668,852]` {
		t.Fatalf("coordinate = %s", args["coordinate"])
	}
}

func TestNormalizeComputerArgumentsUnwrapsItemsKey(t *testing.T) {
	args := normalizedArgs(t, `{"action":"left_click","coordinate":{"items":[10,20]}}`)
	if string(args["coordinate"]) != `[10,20]` {
		t.Fatalf("coordinate = %s", args["coordinate"])
	}
}

func TestNormalizeComputerArgumentsCoercesStringElements(t *testing.T) {
	args := normalizedArgs(t, `{"action":"left_click","coordinate":{"item":["525","649"]}}`)
	if string(args["coordinate"]) != `[525,649]` {
		t.Fatalf("coordinate = %s", args["coordinate"])
	}
}

func TestNormalizeComputerArgumentsAcceptsXYObject(t *testing.T) {
	args := normalizedArgs(t, `{"action":"left_click","coordinate":{"x":12,"y":34}}`)
	if string(args["coordinate"]) != `[12,34]` {
		t.Fatalf("coordinate = %s", args["coordinate"])
	}
}

func TestNormalizeComputerArgumentsNormalizesStartCoordinate(t *testing.T) {
	args := normalizedArgs(t, `{"action":"left_click_drag","start_coordinate":{"item":["1","2"]},"coordinate":[3,4]}`)
	if string(args["start_coordinate"]) != `[1,2]` {
		t.Fatalf("start_coordinate = %s", args["start_coordinate"])
	}
	if string(args["coordinate"]) != `[3,4]` {
		t.Fatalf("coordinate = %s", args["coordinate"])
	}
}

func TestNormalizeComputerArgumentsUnwrapsNestedListLevels(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want string
	}{
		// The regression: the serializer sometimes wraps the pair in an extra
		// list level, which decoded as "cannot unmarshal array into ... int".
		{`{"action":"left_click","coordinate":[[525,649]]}`, `{"coordinate":[525,649]}`},
		{`{"action":"left_click","coordinate":[[[525,649]]]}`, `{"coordinate":[525,649]}`},
		{`{"action":"left_click","coordinate":{"item":[[525,649]]}}`, `{"coordinate":[525,649]}`},
		{`{"action":"left_click","coordinate":[{"item":[525,649]}]}`, `{"coordinate":[525,649]}`},
		{`{"action":"left_click","coordinate":[{"x":525,"y":649}]}`, `{"coordinate":[525,649]}`},
		{`{"action":"left_click","coordinate":{"item":{"item":{"item":[525,649]}}}}`, `{"coordinate":[525,649]}`},
		// The same wrappers around other field types collapse to the scalar.
		{`{"action":"wait","duration":{"item":"2"}}`, `{"duration":2}`},
		{`{"action":"wait","duration":{"item":2}}`, `{"duration":2}`},
		{`{"action":"type","text":{"item":"hi"}}`, `{"text":"hi"}`},
	} {
		raw := normalizeComputerArguments(json.RawMessage(tc.raw))
		var args map[string]json.RawMessage
		if err := json.Unmarshal(raw, &args); err != nil {
			t.Fatalf("normalized arguments for %s are invalid JSON: %v", tc.raw, err)
		}
		var want map[string]json.RawMessage
		if err := json.Unmarshal(json.RawMessage(tc.want), &want); err != nil {
			t.Fatalf("test want %s is invalid JSON: %v", tc.want, err)
		}
		for key, wantValue := range want {
			if string(args[key]) != string(wantValue) {
				t.Fatalf("%s for %s = %s, want %s", key, tc.raw, args[key], wantValue)
			}
		}
	}
}

func TestNormalizeComputerArgumentsUnwrapsArgumentEnvelope(t *testing.T) {
	for _, raw := range []string{
		`{"item":{"action":"left_click","coordinate":[1,2]}}`,
		`[{"action":"left_click","coordinate":[1,2]}]`,
		`{"item":[{"action":"left_click","coordinate":[1,2]}]}`,
	} {
		args := normalizedArgs(t, raw)
		if string(args["action"]) != `"left_click"` || string(args["coordinate"]) != `[1,2]` {
			t.Fatalf("args for %s = %v", raw, args)
		}
	}
}

func TestNormalizeComputerArgumentsLeavesUnrewritableValues(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want string
	}{
		{`{"action":"left_click","coordinate":null}`, `null`},
		{`{"action":"left_click","coordinate":[525]}`, `[525]`},
		{`{"action":"left_click","coordinate":["a","b"]}`, `["a","b"]`},
		{`{"action":"left_click","coordinate":{"item":"x"}}`, `"x"`},
		// A multi-key object is a real map, not an item wrapper.
		{`{"action":"left_click","coordinate":{"item":[1,2],"other":0}}`, `{"item":[1,2],"other":0}`},
	} {
		args := normalizedArgs(t, tc.raw)
		if string(args["coordinate"]) != tc.want {
			t.Fatalf("coordinate for %s = %s, want %s", tc.raw, args["coordinate"], tc.want)
		}
	}
}

func TestNormalizeComputerArgumentsCoercesNumericStrings(t *testing.T) {
	args := normalizedArgs(t, `{"action":"wait","duration":"2","scroll_amount":"3"}`)
	if string(args["duration"]) != `2` {
		t.Fatalf("duration = %s", args["duration"])
	}
	if string(args["scroll_amount"]) != `3` {
		t.Fatalf("scroll_amount = %s", args["scroll_amount"])
	}
}

func TestNormalizeComputerArgumentsLeavesStringsUntouched(t *testing.T) {
	args := normalizedArgs(t, `{"action":"type","text":"{not json}","key":"ctrl+l"}`)
	if string(args["text"]) != `"{not json}"` {
		t.Fatalf("text = %s", args["text"])
	}
}

func TestUnknownComputerArgument(t *testing.T) {
	for raw, want := range map[string]string{
		`{"action":"screenshot","bogus":1}`:                                `"bogus"`,
		`{"actions":[{"action":"wait"},{"action":"key","keys":["Tab"]}]}`:  `"keys" in action 2`,
		`{"action":"screenshot","coordinate":[1,2]}`:                       "",
		`{"actions":[{"action":"wait"}],"settle_ms":0,"screenshot":false}`: "",
	} {
		err := unknownComputerArgument(json.RawMessage(raw))
		if want == "" && err != nil || want != "" && (err == nil || !strings.Contains(err.Error(), want)) {
			t.Errorf("%s: error = %v, want %q", raw, err, want)
		}
	}
}

func TestNormalizeComputerArgumentsRewritesActionLists(t *testing.T) {
	want := `{"actions":[{"action":"left_click","coordinate":[4,5]}],"screenshot":false,"settle_ms":250}`
	for _, raw := range []string{
		`{"actions":[{"action":"left_click","coordinate":["4","5"]}],"screenshot":"false","settle_ms":"250"}`,
		`{"actions":{"item":{"action":"left_click","coordinate":{"x":4,"y":5}}},"screenshot":"False","settle_ms":{"item":"250"}}`,
		`{"actions":{"action":"left_click","coordinate":[[4,5]]},"screenshot":false,"settle_ms":250}`,
		`{"actions":"[{\"action\":\"left_click\",\"coordinate\":[4,5]}]","screenshot":false,"settle_ms":250}`,
	} {
		if got := string(normalizeComputerArguments(json.RawMessage(raw))); got != want {
			t.Errorf("%s\n got %s\nwant %s", raw, got, want)
		}
	}
}
