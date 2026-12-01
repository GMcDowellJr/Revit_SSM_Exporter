"""Fixed probe registry. Configuration can never select an import path."""
from __future__ import absolute_import


PROBE_MODULES = {
    # Diagnostic probes for the Stage A color-ID buffer anomaly investigation.
    # They go through the generic passthrough adapter and are analyzed by
    # `analyze_stage_a_probe.py --export-metrics`, not by the campaign
    # acceptance path, so they are deliberately absent from that analyzer's
    # SUPPORTED_PROBES map.
    "stage_a_drift_onset": "tests.dynamo.probe_stage_a_drift_onset",
    "stage_a_white_blend": "tests.dynamo.probe_stage_a_white_blend",
    "stage_a_external_sources": "tests.dynamo.probe_stage_a_external_sources",
    "stage_a_graphics_semantics": "tests.dynamo.probe_stage_a_graphics_semantics",
    "stage_a_image_alignment": "tests.dynamo.probe_stage_a_image_alignment",
    "stage_a_minimum_id_mutations": "tests.dynamo.probe_stage_a_minimum_id_mutations",
    "stage_a_model_linework": "tests.dynamo.probe_stage_a_model_linework",
    "stage_a_transaction_group_export": "tests.dynamo.probe_stage_a_transaction_group_export",
    "stage_a_anno_pass_variants": "tests.dynamo.probe_stage_a_anno_pass_variants",
}

# Standalone Dynamo-node probes: pasted into a Python node, IN[] in, OUT the
# record's path. They take several views per run, so they do NOT fit the
# per-view ``invoke(view, settings, output_directory)`` adapter and are never
# in build_registry(). Listed so the probe and its analyzer can be found by
# id; tests/dynamo/README.md documents each.
STANDALONE_PROBES = {
    "export_setofviews": "tests.dynamo.probe_export_setofviews",
}


def _adapter(module_name):
    def invoke(view, settings, output_directory):
        # Import names are fixed above; no configured path reaches importlib.
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = dict(settings)
        arguments["raw_view"] = view
        arguments["output_dir"] = output_directory
        return module.run_probe(**arguments)
    return invoke


# Runtime kwargs stage_a_minimum_id_mutations.run_probe() actually accepts
# (excluding raw_view/output_dir, which the adapter always injects itself).
_MINIMUM_ID_MUTATIONS_RUNTIME_SETTINGS = frozenset((
    "max_elements", "selection", "resolution_policy", "target_dpi",
    "fixed_pixel_width", "max_pixel_dimension", "repo_root",
))
# Campaign-facing setting name -> probe-facing kwarg name.
_MINIMUM_ID_MUTATIONS_ALIASES = {"dpi": "target_dpi", "pixel_size": "fixed_pixel_width"}
# Analysis/provenance-only metadata a campaign job may carry in `settings`;
# it is retained in the manifest's `requested_settings` for the analyzer, but
# must never reach run_probe().
_MINIMUM_ID_MUTATIONS_ANALYSIS_ONLY = frozenset(("comparison_reference",))


def _minimum_id_mutations_variant_names(module):
    """The probe's real, current supported variant/selection vocabulary,
    computed the same way _run_native() does, without touching Revit."""
    baseline_mutations = ("detach_template", "hide_annotation_categories", "smooth_edges_off", "display_style_flat_colors")
    variants = module.generate_stage1_variants(flat_colors_supported=True) + module.generate_stage2_variants(baseline_mutations)
    return [item["name"] for item in variants]


def _resolve_minimum_id_mutations_settings(module, settings, output_directory, variant=None):
    """Explicit adapter boundary for stage_a_minimum_id_mutations:

    * campaign ``dpi``          -> run_probe(target_dpi=...)
    * campaign job ``variant``  -> run_probe(selection=...)
    * ``comparison_reference``  -> analysis-only; stripped, never forwarded

    Rejects unknown settings, unsupported aliases, conflicting dpi/target_dpi,
    and unknown variants/selections - all without starting a transaction or
    exporting a TIFF, so this same function is reused as validate_settings for
    validation-only mode.
    """
    if not output_directory:
        raise ValueError("output_directory is required")
    settings = dict(settings)
    for alias, canonical in _MINIMUM_ID_MUTATIONS_ALIASES.items():
        if alias not in settings:
            continue
        aliased_value = settings.pop(alias)
        if canonical in settings and settings[canonical] != aliased_value:
            raise ValueError("conflicting {0} and {1} settings for stage_a_minimum_id_mutations".format(alias, canonical))
        settings.setdefault(canonical, aliased_value)
    for key in _MINIMUM_ID_MUTATIONS_ANALYSIS_ONLY:
        settings.pop(key, None)
    selection = settings.pop("selection", None)
    if selection is None:
        selection = variant
    if selection is not None:
        settings["selection"] = selection
    unknown = sorted(set(settings) - _MINIMUM_ID_MUTATIONS_RUNTIME_SETTINGS)
    if unknown:
        raise ValueError("Unknown settings for stage_a_minimum_id_mutations: {0}".format(unknown))
    if settings.get("selection") is not None:
        from tests.dynamo.stage_a_probe_contract import select_named
        select_named(settings["selection"], _minimum_id_mutations_variant_names(module), "minimum-ID variant(s)")
    return settings


def _minimum_id_mutations_adapter(module_name):
    def invoke(view, settings, output_directory, variant=None):
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = _resolve_minimum_id_mutations_settings(module, settings, output_directory, variant)
        arguments["raw_view"] = view
        arguments["output_dir"] = output_directory
        return module.run_probe(**arguments)

    def validate_settings(settings, output_directory, variant=None):
        module = __import__(module_name, fromlist=["run_probe"])
        _resolve_minimum_id_mutations_settings(module, settings, output_directory, variant)

    invoke.validate_settings = validate_settings
    return invoke


def _transaction_adapter(doc, module_name):
    def resolve_elements(settings):
        arguments = dict(settings)
        integer_ids = arguments.pop("element_ids", [])
        unique_ids = arguments.pop("element_unique_ids", [])
        if "raw_elements" in arguments:
            raise ValueError("raw_elements cannot be supplied by JSON; use element_ids or element_unique_ids")
        if not isinstance(integer_ids, list) or not isinstance(unique_ids, list):
            raise ValueError("element_ids and element_unique_ids must be arrays")
        elements = []
        for unique_id in unique_ids:
            element = doc.GetElement(str(unique_id))
            if element is None:
                raise ValueError("No element has UniqueId {0}".format(unique_id))
            elements.append(element)
        if integer_ids:
            if any(isinstance(value, bool) or not isinstance(value, int) for value in integer_ids):
                raise ValueError("element_ids must contain integers")
            from Autodesk.Revit.DB import ElementId
            for integer_id in integer_ids:
                try:
                    element_id = ElementId(integer_id)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("Invalid element id: {0!r}".format(integer_id))
                element = doc.GetElement(element_id)
                if element is None:
                    raise ValueError("No element has ElementId {0}".format(integer_id))
                elements.append(element)
        if not elements:
            raise ValueError("stage_a_transaction_group_export requires element_ids or element_unique_ids")
        return elements, arguments

    def invoke(view, settings, output_directory):
        module = __import__(module_name, fromlist=["run_probe"])
        elements, arguments = resolve_elements(settings)
        return module.run_probe(raw_view=view, raw_elements=elements,
                                output_dir=output_directory, **arguments)
    invoke.validate_settings = lambda settings, output_directory: resolve_elements(settings)
    return invoke


# Runtime kwargs stage_a_external_sources.run_probe() actually accepts
# (excluding raw_view/output_dir/raw_links/raw_dwgs, which the adapter always
# supplies itself - raw_links/raw_dwgs are resolved from campaign-facing
# settings below, never forwarded as JSON).
_EXTERNAL_SOURCES_RUNTIME_SETTINGS = frozenset((
    "selection", "resolution_policy", "target_dpi", "fixed_pixel_width", "max_pixel_dimension",
))
# Campaign-facing setting name -> probe-facing kwarg name, shared by every
# specialized adapter below: none of these probes accept `dpi` directly
# (only `target_dpi`), but `dpi` is the campaign-wide convention used
# throughout examples/stage_a_campaign.json, matching the alias
# stage_a_minimum_id_mutations already accepted before any of this file's
# other adapters existed.
_DPI_ALIAS = {"dpi": "target_dpi"}


def _apply_dpi_alias(arguments, probe_id):
    for alias, canonical in _DPI_ALIAS.items():
        if alias not in arguments:
            continue
        aliased_value = arguments.pop(alias)
        if canonical in arguments and arguments[canonical] != aliased_value:
            raise ValueError("conflicting {0} and {1} settings for {2}".format(alias, canonical, probe_id))
        arguments.setdefault(canonical, aliased_value)


def _default_if_absent_or_null(arguments, key, default):
    """Pop ``key``, substituting ``default`` only when it was absent or an
    explicit JSON ``null`` - never for another falsey value (``""``, ``0``,
    ``False``). A blanket ``value or default`` would silently turn a
    malformed non-array setting into a valid empty one, masking exactly the
    configuration error validation exists to catch."""
    value = arguments.pop(key, default)
    return default if value is None else value


def _resolve_element_references(doc, unique_ids, integer_ids, label, expected_class=None):
    """Resolve a campaign-facing (unique_id-or-integer) element reference list
    to real Revit elements. Shared shape with _transaction_adapter's
    resolve_elements: UniqueId is preferred, ElementId is a supported
    fallback, and everything is validated before any element is touched.

    ``expected_class`` (optional) rejects a resolved element that is not an
    instance of it - a valid UniqueId/ElementId naming the wrong kind of
    element (e.g. an ordinary host element instead of a RevitLinkInstance)
    would otherwise be accepted here and only fail later, deep inside
    _discover_assignments, as a silently skipped/inconclusive source
    variant rather than a loud, preflight-catchable configuration error."""
    if not isinstance(unique_ids, list) or not isinstance(integer_ids, list):
        raise ValueError("{0}_unique_ids and {0}_ids must be arrays".format(label))
    def _check_class(element, reference):
        if expected_class is not None and not isinstance(element, expected_class):
            raise ValueError("{0} {1!r} resolved to a {2}, not a {3}".format(
                label, reference, type(element).__name__, expected_class.__name__))
        return element
    elements = []
    for unique_id in unique_ids:
        element = doc.GetElement(str(unique_id))
        if element is None:
            raise ValueError("No element has UniqueId {0}".format(unique_id))
        elements.append(_check_class(element, unique_id))
    if integer_ids:
        if any(isinstance(value, bool) or not isinstance(value, int) for value in integer_ids):
            raise ValueError("{0}_ids must contain integers".format(label))
        from Autodesk.Revit.DB import ElementId
        for integer_id in integer_ids:
            try:
                element_id = ElementId(integer_id)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("Invalid element id: {0!r}".format(integer_id))
            element = doc.GetElement(element_id)
            if element is None:
                raise ValueError("No element has ElementId {0}".format(integer_id))
            elements.append(_check_class(element, integer_id))
    return elements


def _external_sources_adapter(doc, module_name):
    """Explicit adapter boundary for stage_a_external_sources.

    run_probe()'s raw_links/raw_dwgs parameters are optional filters, not
    required identity - _discover_assignments() always auto-discovers
    candidates from the target view first, and only narrows that discovered
    set when a non-empty raw_links/raw_dwgs is supplied (see
    PROBE_STAGE_A_EXTERNAL_SOURCES.md). Campaign JSON can only carry element
    identity, never a live element, so this adapter resolves campaign-facing
    ``link_instance_unique_ids`` / ``link_instance_ids`` and
    ``dwg_import_unique_ids`` / ``dwg_import_ids`` into ``raw_links`` /
    ``raw_dwgs`` before dispatch - mirroring _transaction_adapter's element
    resolution for stage_a_transaction_group_export, but additionally
    checking each resolved element is actually a RevitLinkInstance /
    ImportInstance (not just any element with a matching UniqueId/ElementId)
    since _transaction_adapter's precedent has no such check.
    Campaign ``dpi`` maps to ``run_probe(target_dpi=...)``, the same alias
    stage_a_minimum_id_mutations already accepts. Rejects unknown settings,
    a conflicting dpi/target_dpi pair, an unresolvable/malformed/wrong-class
    reference list, an unknown ``selection``, and an invalid resolution
    combination - all without starting a transaction or exporting a TIFF, so
    this same function is reused as validate_settings. Resolution/selection
    values are validated by calling the probe module's own parsers (rather
    than a second, driftable copy of its accepted values), matching exactly
    what a real invocation would accept or reject.
    """
    def resolve(settings):
        module = __import__(module_name, fromlist=["run_probe"])
        from Autodesk.Revit.DB import RevitLinkInstance, ImportInstance
        arguments = dict(settings)
        raw_links = _resolve_element_references(
            doc, _default_if_absent_or_null(arguments, "link_instance_unique_ids", []),
            _default_if_absent_or_null(arguments, "link_instance_ids", []), "link_instance",
            expected_class=RevitLinkInstance)
        raw_dwgs = _resolve_element_references(
            doc, _default_if_absent_or_null(arguments, "dwg_import_unique_ids", []),
            _default_if_absent_or_null(arguments, "dwg_import_ids", []), "dwg_import",
            expected_class=ImportInstance)
        _apply_dpi_alias(arguments, "stage_a_external_sources")
        unknown = sorted(set(arguments) - _EXTERNAL_SOURCES_RUNTIME_SETTINGS)
        if unknown:
            raise ValueError("Unknown settings for stage_a_external_sources: {0}".format(unknown))
        if "selection" in arguments:
            module.select_variants(arguments["selection"])
        module._resolution_runs(  # noqa: SLF001 - reuse the probe's own parser, not a driftable copy
            arguments.get("resolution_policy", module.DEFAULT_RESOLUTION_POLICY),
            arguments.get("target_dpi", module.DEFAULT_TARGET_DPI),
            arguments.get("fixed_pixel_width", module.DEFAULT_FIXED_PIXEL_WIDTH),
            arguments.get("max_pixel_dimension", module.DEFAULT_MAX_PIXEL_DIMENSION))
        return raw_links, raw_dwgs, arguments

    def invoke(view, settings, output_directory):
        module = __import__(module_name, fromlist=["run_probe"])
        raw_links, raw_dwgs, arguments = resolve(settings)
        return module.run_probe(raw_view=view, output_dir=output_directory,
                                raw_links=raw_links, raw_dwgs=raw_dwgs, **arguments)

    def validate_settings(settings, output_directory):
        resolve(settings)

    invoke.validate_settings = validate_settings
    return invoke


# stage_a_image_alignment and stage_a_model_linework, like
# stage_a_external_sources above, only accept target_dpi - not dpi - and
# previously went through the generic passthrough adapter with no aliasing
# at all, so every campaign job using the campaign-wide `dpi` convention
# (examples/stage_a_campaign.json uses it throughout Stages 2-4 and 6-7)
# would fail at execution time with "run_probe() got an unexpected keyword
# argument 'dpi'" the same way the stage_a_external_sources jobs did before
# this file's shared _apply_dpi_alias() was added.
_IMAGE_ALIGNMENT_RUNTIME_SETTINGS = frozenset((
    "mode", "create_markers", "resolution_policy", "target_dpi", "fixed_pixel_width",
    "max_pixel_dimension", "resolution_cases", "repetition_count",
))


def _image_alignment_adapter(module_name):
    """Explicit adapter boundary for stage_a_image_alignment: campaign `dpi`
    maps to run_probe(target_dpi=...) as above. `mode`, `repetition_count`,
    and resolution values are validated through the probe's own
    SUPPORTED_MODES/select_resolution_runs (not a second, driftable copy of
    accepted values) without starting a transaction or exporting a TIFF, so
    this same function backs validate_settings.

    `mode` is normalized (``str(mode or "all").strip().lower()``) with the
    exact same logic _run_native() applies before its own SUPPORTED_MODES
    check - matching this, not just the raw membership test, so a
    runtime-legal value like "ALL" or " model_bounds " (or an explicit
    null) is not rejected here only to succeed at real dispatch.
    """
    def resolve(settings):
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = dict(settings)
        _apply_dpi_alias(arguments, "stage_a_image_alignment")
        unknown = sorted(set(arguments) - _IMAGE_ALIGNMENT_RUNTIME_SETTINGS)
        if unknown:
            raise ValueError("Unknown settings for stage_a_image_alignment: {0}".format(unknown))
        normalized_mode = str(arguments.get("mode") or "all").strip().lower()
        if normalized_mode not in module.SUPPORTED_MODES:
            raise ValueError("Unsupported export mode {0!r}. Expected one of {1}".format(arguments.get("mode"), module.SUPPORTED_MODES))
        if "repetition_count" in arguments:
            try:
                repetition_count = int(arguments["repetition_count"])
            except (TypeError, ValueError):
                raise ValueError("repetition_count must be an integer")
            if repetition_count < 1:
                raise ValueError("repetition_count must be at least 1")
        module.select_resolution_runs(
            arguments.get("resolution_cases", "all"),
            arguments.get("resolution_policy", module.DEFAULT_RESOLUTION_POLICY),
            arguments.get("target_dpi", module.DEFAULT_TARGET_DPI),
            arguments.get("fixed_pixel_width", module.DEFAULT_FIXED_PIXEL_WIDTH),
            arguments.get("max_pixel_dimension", module.DEFAULT_MAX_PIXEL_DIMENSION))
        return arguments

    def invoke(view, settings, output_directory):
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = resolve(settings)
        return module.run_probe(raw_view=view, output_dir=output_directory, **arguments)

    def validate_settings(settings, output_directory):
        resolve(settings)

    invoke.validate_settings = validate_settings
    return invoke


_MODEL_LINEWORK_RUNTIME_SETTINGS = frozenset((
    "selection", "resolution_policy", "target_dpi", "fixed_pixel_width", "max_pixel_dimension",
))


def _model_linework_adapter(module_name):
    """Explicit adapter boundary for stage_a_model_linework: campaign `dpi`
    maps to run_probe(target_dpi=...) as above. `selection` and resolution
    values are validated through the probe's own _select_modes/_resolution_runs
    (reused rather than duplicated, same as the other specialized adapters
    above) without starting a transaction or exporting a TIFF, so this same
    function backs validate_settings.

    NOTE: run_probe() only accepts `selection` (one of MODES, e.g.
    "hidden_line_white_fill_black_lines") to choose a display/fill/line
    configuration - there is no display_style/fills/lines/bounds kwarg.
    examples/stage_a_campaign.json's Stage 3/6 jobs previously authored
    settings in that older shape ({"display_style": "HiddenLine", "fills":
    "white", "lines": "black", "bounds": "..."}); "HiddenLine display + white
    fills + black lines" is an exact match for the `hidden_line_white_fill_black_lines`
    mode's own documented description (see PROBE_STAGE_A_MODEL_LINEWORK.md),
    so those 8 jobs were updated to `"selection": "hidden_line_white_fill_black_lines"`.
    `bounds` ("id_raster" / "accepted_id_raster") was dropped rather than
    mapped: neither string, nor a `bounds` setting at all, appears anywhere
    in this probe's implementation or in the repository's git history back
    to the campaign file's original commit - it never corresponded to a real
    capability.
    """
    def resolve(settings):
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = dict(settings)
        _apply_dpi_alias(arguments, "stage_a_model_linework")
        unknown = sorted(set(arguments) - _MODEL_LINEWORK_RUNTIME_SETTINGS)
        if unknown:
            raise ValueError("Unknown settings for stage_a_model_linework: {0}".format(unknown))
        if "selection" in arguments:
            module._select_modes(arguments["selection"])  # noqa: SLF001 - reuse the probe's own parser, not a driftable copy
        module._resolution_runs(  # noqa: SLF001 - reuse the probe's own parser, not a driftable copy
            arguments.get("resolution_policy", module.DEFAULT_RESOLUTION_POLICY),
            arguments.get("target_dpi", module.DEFAULT_TARGET_DPI),
            arguments.get("fixed_pixel_width", module.DEFAULT_FIXED_PIXEL_WIDTH),
            arguments.get("max_pixel_dimension", module.DEFAULT_MAX_PIXEL_DIMENSION))
        return arguments

    def invoke(view, settings, output_directory):
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = resolve(settings)
        return module.run_probe(raw_view=view, output_dir=output_directory, **arguments)

    def validate_settings(settings, output_directory):
        resolve(settings)

    invoke.validate_settings = validate_settings
    return invoke


_DRIFT_ONSET_RUNTIME_SETTINGS = frozenset((
    "selection", "repetitions", "pixel_sizes", "export_dpi", "d2_steps",
    "tile_grid", "max_elements", "repo_root",
))
_WHITE_BLEND_RUNTIME_SETTINGS = frozenset((
    "selection", "element_ids", "export_dpi", "pixel_size", "max_elements", "repo_root",
))

# Runtime kwargs stage_a_anno_pass_variants.run_probe() actually accepts,
# excluding raw_view/output_dir which the adapter injects.
_ANNO_PASS_VARIANTS_RUNTIME_SETTINGS = frozenset((
    "selection", "export_dpi",
    "authored_override_scan_max", "model_reexport_check", "repo_root",
))
# ALSO GONE, in round 2 (revised): expanded_frame_margin_in. It sized B', the
# expanded frame v6 handed the annotation pass as its CROP -- and the capture
# no longer modifies the crop, so v6 was dropped and B' deleted with it. Refused
# by name through the same absence, for the same reason as the setting below.
# GONE in round 2, not merely unused. The category-based white filter it
# configured is retired: suppression runs off the membership split now, so
# "should Detail Items and Lines be included" -- a question only a
# category-level mechanism has to ask -- has no premise left. Kept in the
# rejection path by NOT being in the set above, so a campaign still carrying it
# is refused with the name rather than silently ignored.


def _anomaly_probe_adapter(module_name, allowed, probe_id):
    """Adapter for the Stage A anomaly probes, with real settings validation.

    The generic passthrough adapter has no ``validate_settings``, so a
    validation-only run would resolve every view and then still let a typo
    like ``"d1_determinsm"`` through to execution -- discovering it only after
    the model was open and a job had started. These probes are driven from a
    checked-in campaign precisely so a person is not hand-entering case names,
    which only helps if the dry run actually checks them.

    Validation reuses each probe's own ``select_cases`` and sweep parser rather
    than a second copy of the accepted values, so the two cannot drift apart.
    It opens no transaction and exports nothing.
    """
    def resolve(settings, output_directory):
        if not output_directory:
            raise ValueError("output_directory is required")
        module = __import__(module_name, fromlist=["run_probe"])
        # Revit holds one Python interpreter open for the whole session, so a
        # probe imported before an edit stays imported after it. The campaign
        # JSON is re-read from disk every run and the probe code is not, which
        # is how a run executed an old probe against a new campaign on
        # 2026-09-16 -- producing a full set of artifacts, none of them
        # flagged, one experiment of which was silently measuring nothing. The
        # dry run is where this belongs: a stale module is cheap to refuse
        # before the model is open and expensive to discover afterwards.
        stale = [record for record in (module.source_records()
                                       if hasattr(module, "source_records") else [])
                 if record.get("stale")]
        if stale:
            raise ValueError(
                "{0} loaded stale source: {1}. Restart Revit (or reset the Dynamo "
                "CPython3 engine) so the edited file is re-imported; the running "
                "interpreter is still holding the version from before the edit.".format(
                    probe_id, ", ".join(str(record.get("file")) for record in stale)))
        arguments = dict(settings)
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise ValueError("Unknown settings for {0}: {1}".format(probe_id, unknown))
        if arguments.get("selection") is not None:
            module.select_cases(arguments["selection"])
        if probe_id == "stage_a_drift_onset" and arguments.get("pixel_sizes") is not None:
            # Native width is not knowable without a document; 10000 is a
            # stand-in that exercises the same parser and the same floor check.
            module.resolve_size_sweep(arguments["pixel_sizes"], 10000.0)
        if probe_id == "stage_a_white_blend" and arguments.get("element_ids") is not None:
            module.parse_element_ids(arguments["element_ids"])
        for key in ("repetitions", "d2_steps", "tile_grid"):
            if key in arguments and (isinstance(arguments[key], bool)
                                     or not isinstance(arguments[key], int)):
                raise ValueError("{0}.{1} must be an integer".format(probe_id, key))
        for key in ("export_dpi", "pixel_size"):
            if arguments.get(key) is not None:
                try:
                    if float(arguments[key]) <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError("{0}.{1} must be a positive number".format(probe_id, key))
        return arguments

    def invoke(view, settings, output_directory):
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = resolve(settings, output_directory)
        return module.run_probe(raw_view=view, output_dir=output_directory, **arguments)

    invoke.validate_settings = lambda settings, output_directory: resolve(settings, output_directory)
    return invoke


def _anno_pass_variants_adapter(module_name):
    """Adapter for stage_a_anno_pass_variants, with real settings validation.

    Validation reuses the probe's OWN ``select_variants`` and ``variant_plan``
    rather than a second copy of the accepted variant names, so the campaign's
    dry run cannot go green over a vocabulary the probe no longer has. It opens
    no transaction and exports nothing, which is what makes it usable as
    ``validate_settings`` in validation-only mode.
    """
    def resolve(settings, output_directory, variant=None):
        if not output_directory:
            raise ValueError("output_directory is required")
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = dict(settings)
        unknown = sorted(set(arguments) - _ANNO_PASS_VARIANTS_RUNTIME_SETTINGS)
        if unknown:
            raise ValueError(
                "Unknown settings for stage_a_anno_pass_variants: {0}".format(unknown))
        # A campaign job's `variant` is this probe's `selection`, the same
        # mapping stage_a_minimum_id_mutations uses. Conflicting values are
        # refused rather than silently preferring one.
        if arguments.get("selection") is None and variant is not None:
            arguments["selection"] = variant
        elif (variant is not None and arguments.get("selection") is not None
                and arguments["selection"] != variant):
            raise ValueError(
                "conflicting job variant {0!r} and selection {1!r} for "
                "stage_a_anno_pass_variants".format(variant, arguments["selection"]))
        if arguments.get("selection") is not None:
            for name in module.select_variants(arguments["selection"]):
                # Not just "is this name known" -- every selected variant's
                # plan is built, so a variant present in the name list but
                # absent from variant_plan's membership sets fails here rather
                # than at export time.
                module.variant_plan(name)
        for key in ("export_dpi",):
            if arguments.get(key) is not None:
                try:
                    if float(arguments[key]) <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError(
                        "stage_a_anno_pass_variants.{0} must be a positive "
                        "number".format(key))
        if arguments.get("authored_override_scan_max") is not None:
            value = arguments["authored_override_scan_max"]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(
                    "stage_a_anno_pass_variants.authored_override_scan_max must be "
                    "a non-negative integer")
        for key in ("model_reexport_check",):
            if key in arguments and not isinstance(arguments[key], bool):
                raise ValueError(
                    "stage_a_anno_pass_variants.{0} must be a boolean".format(key))
        return arguments

    def invoke(view, settings, output_directory, variant=None):
        module = __import__(module_name, fromlist=["run_probe"])
        arguments = resolve(settings, output_directory, variant)
        return module.run_probe(raw_view=view, output_dir=output_directory,
                                **arguments)

    invoke.validate_settings = (
        lambda settings, output_directory, variant=None:
        resolve(settings, output_directory, variant))
    return invoke


def build_registry(doc=None):
    specialized = {"stage_a_transaction_group_export", "stage_a_minimum_id_mutations", "stage_a_external_sources",
                   "stage_a_image_alignment", "stage_a_model_linework",
                   "stage_a_drift_onset", "stage_a_white_blend",
                   "stage_a_anno_pass_variants"}
    registry = {probe_id: _adapter(module) for probe_id, module in PROBE_MODULES.items()
                if probe_id not in specialized}
    registry["stage_a_minimum_id_mutations"] = _minimum_id_mutations_adapter(PROBE_MODULES["stage_a_minimum_id_mutations"])
    registry["stage_a_image_alignment"] = _image_alignment_adapter(PROBE_MODULES["stage_a_image_alignment"])
    registry["stage_a_model_linework"] = _model_linework_adapter(PROBE_MODULES["stage_a_model_linework"])
    registry["stage_a_drift_onset"] = _anomaly_probe_adapter(
        PROBE_MODULES["stage_a_drift_onset"], _DRIFT_ONSET_RUNTIME_SETTINGS, "stage_a_drift_onset")
    registry["stage_a_white_blend"] = _anomaly_probe_adapter(
        PROBE_MODULES["stage_a_white_blend"], _WHITE_BLEND_RUNTIME_SETTINGS, "stage_a_white_blend")
    transaction_module = PROBE_MODULES["stage_a_transaction_group_export"]
    registry["stage_a_transaction_group_export"] = (_transaction_adapter(doc, transaction_module)
                                                       if doc is not None else _adapter(transaction_module))
    registry["stage_a_anno_pass_variants"] = _anno_pass_variants_adapter(
        PROBE_MODULES["stage_a_anno_pass_variants"])
    external_sources_module = PROBE_MODULES["stage_a_external_sources"]
    registry["stage_a_external_sources"] = (_external_sources_adapter(doc, external_sources_module)
                                              if doc is not None else _adapter(external_sources_module))
    return registry
