// Copyright Epic Games, Inc. All Rights Reserved.

using UnrealBuildTool;

public class UniversalRigBridgeImporter : ModuleRules
{
	public UniversalRigBridgeImporter(ReadOnlyTargetRules Target) : base(Target)
	{
		PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;

		PublicDependencyModuleNames.AddRange(
			new string[]
			{
				"Core",
				"CoreUObject",
				"Engine",
			}
		);

		PrivateDependencyModuleNames.AddRange(
			new string[]
			{
				"UnrealEd",
				"Slate",
				"SlateCore",
				"AssetRegistry",
				"Json",
				// Used to run the Python importer that does the actual asset work.
				"PythonScriptPlugin",
			}
		);
	}
}
