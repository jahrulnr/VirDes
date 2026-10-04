package mcpserver

import (
	"bytes"
	"encoding/json"
	"math"
	"strconv"
	"strings"
)

// pointFields are the [x, y] pointer arguments of the computer tool.
var pointFields = map[string]bool{
	"coordinate":       true,
	"start_coordinate": true,
}

// numberFields are scalar numeric arguments of the computer tool.
var numberFields = map[string]bool{
	"duration":      true,
	"scroll_amount": true,
}

// computerFields is the set of argument names the computer tool accepts. It
// mirrors the advertised input schema's additionalProperties:false contract.
var computerFields = map[string]bool{
	"action":           true,
	"coordinate":       true,
	"start_coordinate": true,
	"text":             true,
	"key":              true,
	"duration":         true,
	"scroll_direction": true,
	"scroll_amount":    true,
	"save_path":        true,
	"url":              true,
}

// normalizeComputerArguments rewrites the argument encodings some MCP clients
// produce for non-string values back into the tool's canonical form. The
// observed client emits XML-serialized tool calls, where a list parameter
// arrives as {"item": [...]}, wrapped in extra list levels as [[x, y]], or
// nested as {"item": {"item": ...}} — varying per call — numbers arrive as
// strings, and points may arrive as {"x": ..., "y": ...}. Every field value,
// and the argument object itself, is peeled through the same wrappers so the
// acceptance of any one wire form is deterministic. The wire contract stays
// the plain array/scalar forms the input schema advertises; anything this
// function cannot rewrite is left untouched so decoding reports it.
func normalizeComputerArguments(raw json.RawMessage) json.RawMessage {
	unwrapped := unwrapWire(raw)
	var args map[string]json.RawMessage
	if err := json.Unmarshal(unwrapped, &args); err != nil || args == nil {
		return raw
	}
	changed := !bytes.Equal(unwrapped, raw)
	for key, value := range args {
		inner := unwrapWire(value)
		var normalized json.RawMessage
		switch {
		case pointFields[key]:
			normalized = normalizePoint(inner)
		case numberFields[key]:
			normalized = normalizeNumber(inner)
		}
		switch {
		case normalized != nil:
			args[key] = normalized
			changed = true
		case !bytes.Equal(inner, value):
			args[key] = inner
			changed = true
		}
	}
	if !changed {
		return raw
	}
	encoded, err := json.Marshal(args)
	if err != nil {
		return raw
	}
	return encoded
}

// unknownComputerArgument reports the first argument name outside the
// advertised schema so callers get an additionalProperties-style error.
func unknownComputerArgument(raw json.RawMessage) string {
	var args map[string]json.RawMessage
	if err := json.Unmarshal(raw, &args); err != nil {
		return ""
	}
	for key := range args {
		if !computerFields[key] {
			return key
		}
	}
	return ""
}

// wireUnwrapDepth bounds how many wrapper layers a single value may carry.
const wireUnwrapDepth = 8

// unwrapWire peels the wrapper shapes the client's list serialization adds
// around a value: single-key {"item": ...}/{"items": ...} objects and
// one-element arrays carrying another composite, in either order, to a
// bounded depth. A [x, y] pair is never unwrapped — its elements are scalars.
func unwrapWire(raw json.RawMessage) json.RawMessage {
	value := raw
	for range wireUnwrapDepth {
		inner, wrapped := itemWrapped(value)
		if !wrapped {
			inner, wrapped = compositeElement(value)
		}
		if !wrapped {
			return value
		}
		value = inner
	}
	return value
}

// itemWrapped returns the inner value of a single-key {"item": ...} or
// {"items": ...} object, the shape XML list serialization produces. Objects
// with additional keys are real maps, not wrappers.
func itemWrapped(raw json.RawMessage) (json.RawMessage, bool) {
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil || len(object) != 1 {
		return nil, false
	}
	if inner, ok := object["item"]; ok {
		return inner, true
	}
	inner, ok := object["items"]
	return inner, ok
}

// compositeElement returns the sole element of a one-element array when that
// element is itself a composite — the extra list level the serializer
// occasionally adds around a value, e.g. coordinate [[x, y]]. Scalar elements
// are left alone so a genuine one-element list keeps its shape.
func compositeElement(raw json.RawMessage) (json.RawMessage, bool) {
	var elements []json.RawMessage
	if err := json.Unmarshal(raw, &elements); err != nil || len(elements) != 1 {
		return nil, false
	}
	trimmed := bytes.TrimSpace(elements[0])
	if len(trimmed) == 0 || (trimmed[0] != '[' && trimmed[0] != '{') {
		return nil, false
	}
	return elements[0], true
}

// normalizePoint rewrites a fully unwrapped point encoding into a canonical
// [x, y] array. It returns nil when the value already needs no rewrite or
// cannot be rewritten, leaving decoding errors to the typed layer.
func normalizePoint(raw json.RawMessage) json.RawMessage {
	if pair, ok := pointPair(raw); ok {
		if encoded, err := json.Marshal(pair); err == nil {
			return encoded
		}
	}
	if pair, ok := pointXY(raw); ok {
		if encoded, err := json.Marshal(pair); err == nil {
			return encoded
		}
	}
	return nil
}

// pointPair converts a two-element JSON array into a [2]int, accepting
// numbers and numeric strings ("525"). Other array sizes are left for the
// service layer to report with its clearer [x, y] pair message.
func pointPair(raw json.RawMessage) ([2]int, bool) {
	var elements []json.RawMessage
	if err := json.Unmarshal(raw, &elements); err != nil || len(elements) != 2 {
		return [2]int{}, false
	}
	x, okX := scalarInteger(elements[0])
	y, okY := scalarInteger(elements[1])
	if !okX || !okY {
		return [2]int{}, false
	}
	return [2]int{x, y}, true
}

// pointXY converts an {"x": ..., "y": ...} object into a [2]int.
func pointXY(raw json.RawMessage) ([2]int, bool) {
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil || object == nil {
		return [2]int{}, false
	}
	rawX, okX := object["x"]
	rawY, okY := object["y"]
	if !okX || !okY {
		return [2]int{}, false
	}
	x, okX := scalarInteger(rawX)
	y, okY := scalarInteger(rawY)
	if !okX || !okY {
		return [2]int{}, false
	}
	return [2]int{x, y}, true
}

// normalizeNumber rewrites a fully unwrapped numeric string ("2", "2.5")
// into a JSON number. Wrapper collapse itself is handled by the caller, so an
// unwrapped literal number needs no rewrite here.
func normalizeNumber(raw json.RawMessage) json.RawMessage {
	var text string
	if err := json.Unmarshal(raw, &text); err != nil {
		return nil
	}
	value, err := strconv.ParseFloat(strings.TrimSpace(text), 64)
	if err != nil {
		return nil
	}
	encoded, err := json.Marshal(value)
	if err != nil {
		return nil
	}
	return encoded
}

// scalarInteger converts a JSON number or numeric string to a rounded int.
func scalarInteger(raw json.RawMessage) (int, bool) {
	var text string
	if err := json.Unmarshal(raw, &text); err == nil {
		value, parseErr := strconv.ParseFloat(strings.TrimSpace(text), 64)
		if parseErr != nil {
			return 0, false
		}
		return int(math.Round(value)), true
	}
	var number float64
	if err := json.Unmarshal(raw, &number); err != nil {
		return 0, false
	}
	return int(math.Round(number)), true
}
