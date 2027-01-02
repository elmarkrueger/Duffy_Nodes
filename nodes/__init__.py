# V3 Schema node definitions for Duffy_Nodes.
# Import each node class here and add it to NODE_LIST.

from .adaptive_resolution_latent import DuffyAdaptiveResolutionLatent
from .advanced_connected_image_stitch import DuffyAdvancedConnectedImageStitch
from .advanced_folder_image_selector import DuffyAdvancedFolderImageSelector
from .advanced_image_adjuster import DuffyAdvancedImageAdjuster
from .advanced_layer_control import DuffyAdvancedLayerControl
from .advanced_text_overlay import DuffyAdvancedTextOverlay
from .audio_duration import DuffyAudioDuration
from .audio_slicer import DuffyAudioSlicer
from .clip_loader import DuffyClipLoader
from .connected_image_stitch import DuffyConnectedImageStitch
from .directory_image_iterator import DuffyDirectoryImageIterator
from .duffy_sam3_mask_editor import DuffySAM3MaskEditor
from .dynamic_float import DuffyDynamicFloat
# Primitive nodes
from .dynamic_integer import DuffyDynamicInteger
from .dynamic_multi_architecture_sampler import \
    DuffyDynamicMultiArchitectureSampler
# Latent nodes (migrated from legacy V1)
from .empty_qwen_latent import DuffyEmptyQwenLatent
from .find_and_replace_text import DuffyFindAndReplaceText
from .five_dynamic_sliders import DuffyFiveDynamicSliders
from .five_float_sliders import DuffyFiveFloatSliders
from .five_int_sliders import DuffyFiveIntSliders
from .float_math import DuffyFloatMath
from .flux2_klein_noise import DuffyFlux2KleinNoise
from .flux_max_shift import DuffyFluxMaxShift
from .gemma_4_12b_analyzer import DuffyGemma4_12B_Analyzer
from .gemma_gguf_analyzer import DuffyGemmaGGUFAnalyzer
from .gemma_ideogram_spatial_architect import DuffyGemmaIdeogramSpatialArchitect
from .image_adjuster import DuffyImageAdjuster
from .image_compare import DuffyImageCompare
from .image_preview import DuffyImagePreview
from .image_stitch import DuffyImageStitch
from .image_styler import DuffyImageStyler
from .image_text_overlay import DuffyImageTextOverlay
from .integer_compare import DuffyIntegerCompare
from .integer_math import DuffyIntegerMath
from .interactive_overlay_compositor import DuffyInteractiveOverlayCompositor
from .interactive_relight import DuffyInteractiveRelight
from .interactive_scheduler import DuffyInteractiveScheduler
from .iterator_current_filename import DuffyIteratorCurrentFilename
from .json_format_string import DuffyJsonFormatString
from .latent_noise_blender import DuffyLatentNoiseBlender
from .load_image_resize import DuffyLoadImageResize
# Logic nodes
from .logic_gate import DuffyLogicGate
from .lora_loader import DuffyLoraLoader
from .lora_prompt_combiner import DuffyLoRaPromptCombiner
from .math_expression import DuffyMathExpression
from .megapixel_resize import DuffyMegapixelResize
from .model_loader import DuffyModelLoader
from .model_selector import DuffyModelSelector
from .multi_pass_node import DuffyMultiPassSampling
from .native_group_controller import (DuffyNativeGroupBypasser,
                                      DuffyNativeGroupMuter,
                                      DuffyNativeSingleGroupBypasser,
                                      DuffyNativeSingleGroupMuter)
from .node_alignment_tool import DuffyNodeAlignmentTool
from .nodes_h3_storyboard import (DuffyH3AVStitcher, DuffyH3ClipCard,
                                  DuffyH3ExecutionEngine,
                                  DuffyH3GlobalMediaVault,
                                  DuffyH3SamplerConfig)
from .omni_model_node import DuffyOmniModelNode
from .power_lora_loader import DuffyPowerLoraLoader
from .primitive_boolean import DuffyPrimitiveBoolean
from .primitive_float import DuffyPrimitiveFloat
from .primitive_integer import DuffyPrimitiveInteger
from .primitive_string import DuffyPrimitiveString
from .primitive_string_multiline import DuffyPrimitiveStringMultiline
from .prompt_box import DuffyPromptBox
from .prompt_loader import DuffyPromptLoader
from .prompt_splitter import DuffyPromptSplitter
from .qwen3_vl_gguf_analyzer import DuffyQwen3VLGGUFAnalyzer
from .qwen38_vlm_prompt_generator import DuffyQwen38VLMPromptGenerator
from .qwen4_unload_vram import DuffyQwen4UnloadVRAM
from .qwen4_vision_prompt import DuffyQwen4VisionPrompt
from .qwen_gguf_analyzer import DuffyQwenGGUFAnalyzer
from .real_time_grading_processor import DuffyRealTimeGradingProcessor
from .resolution_selector import DuffyResolutionSelector
# Image processing nodes (migrated from legacy V1)
from .rgba_to_rgb import DuffyRGBAtoRGB
from .rich_text_note import DuffyRichTextNote
from .save_image_sidecar import DuffySaveImageWithSidecar
from .seed import DuffySeed
from .seven_float_sliders import DuffySevenFloatSliders
from .seven_int_sliders import DuffySevenIntSliders
from .seven_wide_float_sliders import DuffySevenWideFloatSliders
from .show_anything import DuffyShowAnything
from .signal_selector import DuffySignalSelector
from .toggle_switch import DuffyToggleSwitch
from .triple_sampler_scheduler import DuffyTripleSamplerScheduler
from .vision_llm_system_prompt_selector import \
    DuffyVisionLLMSystemPromptSelector

NODE_LIST = [
    DuffyAudioSlicer,
    DuffyAudioDuration,
    DuffyClipLoader,
    DuffySignalSelector,
    DuffyLoRaPromptCombiner,
    DuffyFindAndReplaceText,
    DuffyFiveDynamicSliders,
    DuffyFiveFloatSliders,
    DuffyFiveIntSliders,
    DuffyFloatMath,
    DuffySevenFloatSliders,
    DuffySevenIntSliders,
    DuffySevenWideFloatSliders,
    DuffyIntegerMath,
    DuffyMathExpression,
    DuffyMultiPassSampling,
    DuffyToggleSwitch,
    # Image processing
    DuffyImageAdjuster,
    DuffyRGBAtoRGB,
    DuffyMegapixelResize,
    DuffyLoadImageResize,
    DuffySaveImageWithSidecar,
    DuffyDirectoryImageIterator,
    DuffyIteratorCurrentFilename,
    DuffyAdvancedFolderImageSelector,
    # Image stitching
    DuffyImageCompare,
    DuffyImageStitch,
    DuffyConnectedImageStitch,
    # Latent nodes
    DuffyAdaptiveResolutionLatent,
    DuffyEmptyQwenLatent,
    DuffyLatentNoiseBlender,
    DuffyFlux2KleinNoise,
    # Primitive nodes
    DuffyDynamicInteger,
    DuffyDynamicFloat,
    DuffyPrimitiveBoolean,
    DuffyPrimitiveInteger,
    DuffyPrimitiveFloat,
    DuffyPrimitiveString,
    DuffyPrimitiveStringMultiline,
    DuffyRichTextNote,
    DuffyPromptBox,
    DuffyPromptLoader,
    DuffyPromptSplitter,
    # Logic nodes
    DuffyIntegerCompare,
    DuffyLogicGate,
    # Selector nodes
    DuffyModelSelector,
    DuffyResolutionSelector,
    # Loaders
    DuffyModelLoader,
    DuffyLoraLoader,
    DuffyPowerLoraLoader,
    # Sampling nodes
    DuffyDynamicMultiArchitectureSampler,
    DuffyTripleSamplerScheduler,
    DuffyFluxMaxShift,
    DuffyInteractiveScheduler,
    # SAM3 nodes
    DuffySAM3MaskEditor,
    # Utility nodes
    DuffySeed,
    DuffyNodeAlignmentTool,
    DuffyJsonFormatString,
    DuffyShowAnything,
    DuffyImageTextOverlay,
    DuffyAdvancedTextOverlay,
    DuffyAdvancedLayerControl,
    DuffyInteractiveOverlayCompositor,
    DuffyInteractiveRelight,
    DuffyRealTimeGradingProcessor,
    DuffyAdvancedImageAdjuster,
    DuffyAdvancedConnectedImageStitch,
    DuffyImagePreview,
    # LLM nodes
    DuffyImageStyler,
    DuffyVisionLLMSystemPromptSelector,
    DuffyGemmaGGUFAnalyzer,
    DuffyGemma4_12B_Analyzer,
    DuffyGemmaIdeogramSpatialArchitect,
    DuffyQwenGGUFAnalyzer,
    DuffyQwen3VLGGUFAnalyzer,
    DuffyQwen38VLMPromptGenerator,
    DuffyQwen4VisionPrompt,
    DuffyQwen4UnloadVRAM,
    DuffyOmniModelNode,
    # Group Control
    DuffyNativeGroupBypasser,
    DuffyNativeGroupMuter,
    DuffyNativeSingleGroupBypasser,
    DuffyNativeSingleGroupMuter,
    # MiniMax-H3 Multi-Clip Storyboard & A/V Stitching
    DuffyH3GlobalMediaVault,
    DuffyH3ClipCard,
    DuffyH3SamplerConfig,
    DuffyH3ExecutionEngine,
    DuffyH3AVStitcher,
]
